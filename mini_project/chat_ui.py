"""Local web chatting UI with unique user registration for Piper TTS and faster-whisper STT."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import sounddevice as sd
import websockets
from websockets.protocol import State

import sender
from auth_store import AuthError, AuthStore

UI_HTML_PATH = Path(__file__).resolve().parent / "chat_ui.html"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "users.db"
DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8080
MAX_CLIPS = 100
MAX_MESSAGES = 200
PRESENCE_TTL_SECONDS = 25.0
HEADSET_KEYWORDS = (
    "headphone",
    "headset",
    "earphone",
    "earbud",
    "airpod",
    "buds",
    "bluetooth",
    "hands-free",
    "handsfree",
    "bthhf",
    "a2dp",
    "wireless",
    "jabra",
    "bose",
    "sony wh",
    "sony wf",
)
_sd_lock = threading.Lock()


def is_headset_name(name: str) -> bool:
    """Return True if an audio device name looks like headphones or Bluetooth audio."""
    lowered = (name or "").lower()
    return any(kw in lowered for kw in HEADSET_KEYWORDS)


def inspect_audio_devices(refresh: bool = True) -> dict[str, Any]:
    """Query host audio input/output devices and detect headphones or Bluetooth headsets."""
    with _sd_lock:
        if refresh:
            try:
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        devices = sd.query_devices()
        default_pair = list(sd.default.device) if sd.default.device is not None else [-1, -1]

    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    headset_inputs: list[str] = []
    headset_outputs: list[str] = []
    default_input: str | None = None
    default_output: str | None = None

    for idx, dev in enumerate(devices):
        name = str(dev.get("name", ""))
        max_in = int(dev.get("max_input_channels", 0))
        max_out = int(dev.get("max_output_channels", 0))
        headset = is_headset_name(name)
        if max_in > 0:
            inputs.append({"index": idx, "name": name, "channels": max_in, "is_headset": headset})
            if headset:
                headset_inputs.append(name)
            if idx == default_pair[0]:
                default_input = name
        if max_out > 0:
            outputs.append({"index": idx, "name": name, "channels": max_out, "is_headset": headset})
            if headset:
                headset_outputs.append(name)
            if idx == default_pair[1]:
                default_output = name

    headset_names = list(dict.fromkeys(headset_outputs + headset_inputs))
    return {
        "ok": True,
        "inputs": inputs,
        "outputs": outputs,
        "default_input": default_input,
        "default_output": default_output,
        "headset_inputs": headset_inputs,
        "headset_outputs": headset_outputs,
        "headset_names": headset_names,
        "headset_connected": bool(headset_names),
    }


class AudioClipStore:
    """Thread-safe bounded in-memory store for WAV clips served to authenticated UI clients."""

    def __init__(self, max_items: int = MAX_CLIPS) -> None:
        self._clips: OrderedDict[str, bytes] = OrderedDict()
        self._lock = threading.Lock()
        self._max_items = max_items

    def put(self, wav_bytes: bytes) -> str:
        clip_id = uuid.uuid4().hex
        with self._lock:
            self._clips[clip_id] = wav_bytes
            while len(self._clips) > self._max_items:
                self._clips.popitem(last=False)
        return clip_id

    def get(self, clip_id: str) -> bytes | None:
        with self._lock:
            return self._clips.get(clip_id)


class ChatRoomStore:
    """Tracks verified online sessions and shared/direct chat messages."""

    def __init__(self, max_messages: int = MAX_MESSAGES) -> None:
        self._cond = threading.Condition()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._messages: list[dict[str, Any]] = []
        self._next_msg_id = 1
        self._version = 0
        self._max_messages = max_messages

    def _prune_locked(self, now: float) -> bool:
        stale = [
            sid
            for sid, info in self._sessions.items()
            if now - info["last_seen_ts"] > PRESENCE_TTL_SECONDS
        ]
        for sid in stale:
            del self._sessions[sid]
        return bool(stale)

    @staticmethod
    def _public_session(info: dict[str, Any]) -> dict[str, Any]:
        return {
            "user_uid": info["user_uid"],
            "handle": info["handle"],
            "display_name": info["display_name"],
            "role": info["role"],
            "color": info["color"],
            "session_id": info["session_id"],
            "device_label": info["device_label"],
            "client_ip": info["client_ip"],
        }

    def touch_session(self, profile: dict[str, Any]) -> list[dict[str, Any]]:
        sid = profile["session_id"]
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            existing = self._sessions.get(sid)
            record = {**profile, "last_seen_ts": now}
            changed = existing is None or any(
                existing.get(k) != record.get(k)
                for k in ("handle", "display_name", "role", "device_label", "client_ip")
            )
            self._sessions[sid] = record
            users = self._list_sessions_locked()
            if changed:
                self._version += 1
                self._cond.notify_all()
            return users

    def remove_sessions(self, session_ids: list[str]) -> None:
        if not session_ids:
            return
        with self._cond:
            removed = False
            for sid in session_ids:
                if sid in self._sessions:
                    del self._sessions[sid]
                    removed = True
            if removed:
                self._version += 1
                self._cond.notify_all()

    def _list_sessions_locked(self) -> list[dict[str, Any]]:
        ordered = sorted(
            self._sessions.values(),
            key=lambda u: (u["handle"], u["session_id"]),
        )
        return [self._public_session(u) for u in ordered]

    def list_online(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._cond:
            if self._prune_locked(now):
                self._version += 1
                self._cond.notify_all()
            return self._list_sessions_locked()

    def add_message(
        self,
        kind: str,
        sender_profile: dict[str, Any],
        text: str = "",
        summary: str = "",
        audio_url: str | None = None,
        stats: str = "",
        recipient_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        recipient_uid = recipient_info["user_uid"] if recipient_info else None
        with self._cond:
            msg = {
                "id": self._next_msg_id,
                "kind": kind,
                "sender": self._public_session(sender_profile),
                "recipient": recipient_info,
                "recipient_uid": recipient_uid,
                "text": text,
                "summary": summary,
                "audio_url": audio_url,
                "stats": stats,
                "timestamp": datetime.now().strftime("%H:%M:%S"),
            }
            self._next_msg_id += 1
            self._messages.append(msg)
            if len(self._messages) > self._max_messages:
                self._messages = self._messages[-self._max_messages :]
            self._version += 1
            self._cond.notify_all()
            return msg

    @staticmethod
    def _visible_to(msg: dict[str, Any], viewer_uid: str | None) -> bool:
        recipient_uid = msg.get("recipient_uid")
        if not recipient_uid:
            return True
        if not viewer_uid:
            return False
        sender_uid = (msg.get("sender") or {}).get("user_uid")
        return viewer_uid == sender_uid or viewer_uid == recipient_uid

    def snapshot(self, viewer_uid: str | None = None, since_id: int = 0) -> dict[str, Any]:
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            messages = [
                m
                for m in self._messages
                if m["id"] > since_id and self._visible_to(m, viewer_uid)
            ]
            return {
                "version": self._version,
                "users": self._list_sessions_locked(),
                "messages": messages,
            }

    def wait_for_change(self, last_version: int, timeout: float = 10.0) -> int:
        with self._cond:
            if self._version == last_version:
                self._cond.wait(timeout=timeout)
            return self._version


class VoiceBridge:
    """Asyncio WebSocket bridge reusing sender.py helpers on a dedicated background loop."""

    def __init__(self, url: str, input_device: int | None = None) -> None:
        self._url = url
        self._input_device = input_device
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="voice-bridge", daemon=True)
        self._ws: websockets.ClientConnection | None = None
        self._lock: asyncio.Lock | None = None
        self._ready = threading.Event()
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._lock = asyncio.Lock()
        self._ready.set()
        self._loop.run_forever()

    def _submit(self, coro: Any, timeout: float = 120.0) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    async def _ensure_ws(self) -> websockets.ClientConnection:
        if self._ws is not None and self._ws.state == State.OPEN:
            return self._ws
        self._ws = await websockets.connect(self._url, max_size=sender.MAX_WS_MESSAGE_BYTES)
        return self._ws

    async def _close_ws(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def _ping_async(self) -> dict[str, Any]:
        assert self._lock is not None
        async with self._lock:
            try:
                ws = await self._ensure_ws()
                await ws.send(json.dumps({"type": "ping"}))
                while True:
                    reply = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    if isinstance(reply, (bytes, bytearray)):
                        continue
                    data = json.loads(reply)
                    if data.get("type") == "pong":
                        return {"connected": True, "url": self._url}
            except Exception as exc:
                await self._close_ws()
                return {"connected": False, "url": self._url, "error": str(exc)}

    async def _set_url_async(self, new_url: str) -> dict[str, Any]:
        assert self._lock is not None
        async with self._lock:
            self._url = new_url
            await self._close_ws()
        return await self._ping_async()

    async def _tts_async(
        self, text: str, play_on: str, play_local: bool, clips: AudioClipStore
    ) -> dict[str, Any]:
        assert self._lock is not None
        async with self._lock:
            tmp_path: Path | None = None
            if play_on in ("sender", "both"):
                fd, raw_path = tempfile.mkstemp(suffix=".wav", prefix="voice_tts_")
                os.close(fd)
                tmp_path = Path(raw_path)

            try:
                for attempt in range(2):
                    try:
                        ws = await self._ensure_ws()
                        res = await sender.send_tts(
                            ws,
                            text,
                            play_on=play_on,
                            play_audio=play_local,
                            save_wav=tmp_path,
                        )
                        break
                    except websockets.ConnectionClosed:
                        await self._close_ws()
                        if attempt == 1:
                            raise

                audio_url: str | None = None
                if tmp_path is not None and tmp_path.exists():
                    wav_bytes = tmp_path.read_bytes()
                    if wav_bytes:
                        clip_id = clips.put(wav_bytes)
                        audio_url = f"/api/audio/{clip_id}.wav"

                return {
                    "ok": True,
                    "audio_url": audio_url,
                    **res,
                }
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    async def _stt_async(self, wav_bytes: bytes, clips: AudioClipStore) -> dict[str, Any]:
        assert self._lock is not None
        async with self._lock:
            clip_id = clips.put(wav_bytes)
            for attempt in range(2):
                try:
                    ws = await self._ensure_ws()
                    res = await sender.send_stt_wav(ws, wav_bytes)
                    return {"ok": True, "audio_url": f"/api/audio/{clip_id}.wav", **res}
                except websockets.ConnectionClosed:
                    await self._close_ws()
                    if attempt == 1:
                        raise
            raise RuntimeError("Failed to send STT audio.")

    async def _rec_async(self, seconds: float, clips: AudioClipStore) -> dict[str, Any]:
        wav_bytes = await asyncio.to_thread(sender.record_fixed_wav, seconds, self._input_device)
        return await self._stt_async(wav_bytes, clips)

    def status(self) -> dict[str, Any]:
        return self._submit(self._ping_async(), timeout=10.0)

    def set_url(self, new_url: str) -> dict[str, Any]:
        return self._submit(self._set_url_async(new_url), timeout=10.0)

    def tts(self, text: str, play_on: str, play_local: bool, clips: AudioClipStore) -> dict[str, Any]:
        return self._submit(self._tts_async(text, play_on, play_local, clips), timeout=120.0)

    def stt(self, wav_bytes: bytes, clips: AudioClipStore) -> dict[str, Any]:
        return self._submit(self._stt_async(wav_bytes, clips), timeout=180.0)

    def rec(self, seconds: float, clips: AudioClipStore) -> dict[str, Any]:
        return self._submit(self._rec_async(seconds, clips), timeout=180.0)

    def close(self) -> None:
        if self._loop.is_running():
            try:
                self._submit(self._close_ws(), timeout=3.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=2.0)


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(
    bridge: VoiceBridge,
    clips: AudioClipStore,
    room: ChatRoomStore,
    auth: AuthStore,
    stop_event: threading.Event,
) -> type[BaseHTTPRequestHandler]:
    """Build an authenticated HTTP request handler."""

    class ChatUIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else "127.0.0.1"

        def _extract_token(self, query: dict[str, list[str]] | None = None) -> str | None:
            auth_header = self.headers.get("Authorization", "").strip()
            if auth_header.lower().startswith("bearer "):
                return auth_header[7:].strip()
            if query and "token" in query and query["token"]:
                return query["token"][0].strip()
            return None

        def _require_user(self, query: dict[str, list[str]] | None = None) -> dict[str, Any] | None:
            user = auth.authenticate(self._extract_token(query))
            if user is None:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Authentication required. Please sign in or register."},
                )
                return None
            return user

        def _require_admin(self, query: dict[str, list[str]] | None = None) -> dict[str, Any] | None:
            user = self._require_user(query)
            if user is None:
                return None
            if user["role"] != "admin":
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "Admin privileges are required for this action."},
                )
                return None
            return user

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return b""
            if length > sender.MAX_WS_MESSAGE_BYTES:
                raise ValueError("Payload exceeds maximum allowed size.")
            return self.rfile.read(length)

        def _resolve_recipient(self, recipient_uid: Any) -> dict[str, Any] | None:
            clean = str(recipient_uid or "").strip()
            if not clean:
                return None
            found = auth.resolve_user_by_uid(clean)
            if found is None:
                raise AuthError("Selected recipient account does not exist.", 404)
            return found

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                html_bytes = UI_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if path == "/api/auth/status":
                self._send_json(HTTPStatus.OK, {"ok": True, **auth.registration_status()})
                return

            if path == "/api/auth/me":
                user = self._require_user(query)
                if user is None:
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "user": user})
                return

            if path == "/api/status":
                user = self._require_user(query)
                if user is None:
                    return
                status = bridge.status()
                status["users_count"] = len(room.list_online())
                self._send_json(HTTPStatus.OK, status)
                return

            if path == "/api/users":
                if self._require_user(query) is None:
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "users": room.list_online()})
                return

            if path == "/api/audio-devices":
                if self._require_user(query) is None:
                    return
                try:
                    self._send_json(HTTPStatus.OK, inspect_audio_devices(refresh=True))
                except Exception as exc:
                    self._send_json(HTTPStatus.OK, {"ok": False, "headset_connected": False, "headset_names": [], "error": str(exc)})
                return

            if path == "/api/room":
                user = self._require_user(query)
                if user is None:
                    return
                since_raw = (query.get("since") or ["0"])[0]
                try:
                    since_id = int(since_raw)
                except ValueError:
                    since_id = 0
                snap = room.snapshot(viewer_uid=user["user_uid"], since_id=since_id)
                self._send_json(HTTPStatus.OK, {"ok": True, **snap})
                return

            if path == "/api/admin/overview":
                if self._require_admin(query) is None:
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "users": auth.list_users(),
                        "invites": auth.list_invites(),
                        **auth.registration_status(),
                    },
                )
                return

            if path == "/api/events":
                user = self._require_user(query)
                if user is None:
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                last_msg_id = 0
                last_version = -1
                try:
                    while not stop_event.is_set():
                        snap = room.snapshot(viewer_uid=user["user_uid"], since_id=last_msg_id)
                        if snap["version"] != last_version:
                            last_version = snap["version"]
                            if snap["messages"]:
                                last_msg_id = snap["messages"][-1]["id"]
                            payload = json.dumps(snap)
                            self.wfile.write(f"event: room\ndata: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        next_version = room.wait_for_change(last_version, timeout=10.0)
                        if next_version != last_version:
                            last_version = -1
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            if path.startswith("/api/audio/") and path.endswith(".wav"):
                if self._require_user(query) is None:
                    return
                clip_id = path[len("/api/audio/") : -len(".wav")]
                wav_bytes = clips.get(clip_id)
                if wav_bytes is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Audio clip not found"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(wav_bytes)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                raw = self._read_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/auth/register":
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    profile, token = auth.register(
                        handle=str(data.get("handle", "")),
                        password=str(data.get("password", "")),
                        display_name=str(data.get("display_name", "")),
                        device_label=str(data.get("device_label", "")),
                        invite_code=str(data.get("invite_code", "")),
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                    )
                    users = room.touch_session(profile)
                    self._send_json(
                        HTTPStatus.CREATED,
                        {"ok": True, "token": token, "user": profile, "users": users},
                    )
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/auth/login":
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    profile, token = auth.login(
                        handle=str(data.get("handle", "")),
                        password=str(data.get("password", "")),
                        device_label=str(data.get("device_label", "")),
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                    )
                    users = room.touch_session(profile)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "token": token, "user": profile, "users": users},
                    )
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/auth/logout":
                token = self._extract_token(query)
                if not token and raw:
                    try:
                        token = str(json.loads(raw.decode("utf-8")).get("token", ""))
                    except Exception:
                        pass
                sid = auth.logout(token)
                if sid:
                    room.remove_sessions([sid])
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/auth/change-password":
                user = self._require_user(query)
                if user is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    current_pw = str(data.get("current_password", ""))
                    new_pw = str(data.get("new_password", ""))
                    revoked_sids = auth.change_password(
                        user_uid=user["user_uid"],
                        current_password=current_pw,
                        new_password=new_pw,
                        keep_session_id=user["session_id"],
                    )
                    room.remove_sessions(revoked_sids)
                    self._send_json(HTTPStatus.OK, {"ok": True, "revoked_other_sessions": len(revoked_sids)})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/presence":
                user = self._require_user(query)
                if user is None:
                    return
                users = room.touch_session(user)
                self._send_json(HTTPStatus.OK, {"ok": True, "user": user, "users": users})
                return

            if path == "/api/presence/leave":
                token = self._extract_token(query)
                if not token and raw:
                    try:
                        token = str(json.loads(raw.decode("utf-8")).get("token", ""))
                    except Exception:
                        pass
                user = auth.authenticate(token)
                if user is not None:
                    room.remove_sessions([user["session_id"]])
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/config":
                if self._require_admin(query) is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    new_url = str(data.get("url", "")).strip()
                    scheme = urlparse(new_url).scheme
                    if scheme not in ("ws", "wss"):
                        raise ValueError("URL must start with ws:// or wss://")
                    status = bridge.set_url(new_url)
                    self._send_json(HTTPStatus.OK, {"ok": True, **status})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/admin/invites":
                admin = self._require_admin(query)
                if admin is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    max_uses = int(data.get("max_uses", 1))
                    expires_hours_raw = data.get("expires_hours", 24)
                    expires_hours = float(expires_hours_raw) if expires_hours_raw else None
                    invite = auth.create_invite(
                        admin_uid=admin["user_uid"],
                        max_uses=max_uses,
                        expires_hours=expires_hours,
                    )
                    self._send_json(HTTPStatus.CREATED, {"ok": True, "invite": invite})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/admin/invites/revoke":
                if self._require_admin(query) is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    auth.revoke_invite(str(data.get("code", "")))
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/admin/users/status":
                admin = self._require_admin(query)
                if admin is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    target_uid = str(data.get("user_uid", "")).strip()
                    is_active = bool(data.get("is_active", False))
                    revoked_sids = auth.set_user_active(admin["user_uid"], target_uid, is_active)
                    room.remove_sessions(revoked_sids)
                    self._send_json(HTTPStatus.OK, {"ok": True, "revoked_sessions": len(revoked_sids)})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/admin/users/reset-password":
                if self._require_admin(query) is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    target_handle = str(data.get("handle", "")).strip()
                    new_pw = str(data.get("new_password", ""))
                    res = auth.reset_password(target_handle, new_pw)
                    room.remove_sessions(res.get("revoked_sessions", []))
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "handle": res["handle"],
                            "revoked_sessions": len(res.get("revoked_sessions", [])),
                        },
                    )
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/chat":
                user = self._require_user(query)
                if user is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if not text:
                        raise ValueError("Message cannot be empty.")
                    recipient = self._resolve_recipient(data.get("recipient_uid"))
                    msg = room.add_message(
                        kind="chat",
                        sender_profile=user,
                        text=text,
                        recipient_info=recipient,
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/tts":
                user = self._require_user(query)
                if user is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if not text:
                        raise ValueError("Text cannot be empty.")
                    play_on = str(data.get("play_on", "sender"))
                    if play_on not in ("sender", "receiver", "both"):
                        raise ValueError("Invalid play_on value.")
                    play_local = bool(data.get("play_local", False))
                    preview = bool(data.get("preview", False))
                    require_headset = bool(data.get("require_headset", False))
                    if play_local and require_headset and not inspect_audio_devices(refresh=True)["headset_connected"]:
                        raise AuthError(
                            "Local speaker playback blocked: connect headphones or Bluetooth, or disable 'Headphone / Bluetooth Only' in Settings.",
                            403,
                        )
                    recipient = self._resolve_recipient(data.get("recipient_uid"))

                    result = bridge.tts(text, play_on=play_on, play_local=play_local, clips=clips)
                    if preview:
                        self._send_json(HTTPStatus.OK, result)
                        return

                    stats = f"Duration: {result.get('duration')}s • Synth: {result.get('synth_ms')}ms • Target: {play_on}"
                    msg = room.add_message(
                        kind="tts",
                        sender_profile=user,
                        text=text,
                        summary="Played on receiver speaker" if play_on == "receiver" else "Synthesized speech",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_info=recipient,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/stt":
                user = self._require_user(query)
                if user is None:
                    return
                try:
                    if not raw:
                        raise ValueError("Empty audio payload.")
                    recipient = self._resolve_recipient(self.headers.get("X-Recipient-Uid"))
                    result = bridge.stt(raw, clips=clips)
                    stats = (
                        f"Language: {result.get('language')} • "
                        f"Duration: {result.get('duration')}s • "
                        f"STT: {result.get('transcribe_ms')}ms"
                    )
                    msg = room.add_message(
                        kind="stt",
                        sender_profile=user,
                        text=result.get("text") or "(no speech detected)",
                        summary="Transcribed voice message",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_info=recipient,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/rec":
                user = self._require_user(query)
                if user is None:
                    return
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    seconds = float(data.get("seconds", 4.0))
                    if seconds <= 0 or seconds > 60:
                        raise ValueError("Duration must be between 0 and 60 seconds.")
                    if bool(data.get("require_headset", False)) and not inspect_audio_devices(refresh=True)["headset_connected"]:
                        raise AuthError(
                            "Device mic blocked: connect headphones or Bluetooth, or disable 'Headphone / Bluetooth Only' in Settings.",
                            403,
                        )
                    recipient = self._resolve_recipient(data.get("recipient_uid"))
                    result = bridge.rec(seconds, clips=clips)
                    stats = (
                        f"Language: {result.get('language')} • "
                        f"Duration: {result.get('duration')}s • "
                        f"STT: {result.get('transcribe_ms')}ms"
                    )
                    msg = room.add_message(
                        kind="stt",
                        sender_profile=user,
                        text=result.get("text") or "(no speech detected)",
                        summary=f"Recorded via sounddevice ({seconds:g}s)",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_info=recipient,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
                except AuthError as exc:
                    self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
                except sd.PortAudioError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": f"No microphone available for sounddevice ({exc}). Use Browser Mic or Upload .wav.",
                        },
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    return ChatUIHandler


def is_port_open(host: str, port: int) -> bool:
    """Return True if a TCP service is already listening on host:port."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Launch an authenticated local web chatting UI for Piper TTS and faster-whisper STT."
    )
    parser.add_argument(
        "--url",
        default=sender.DEFAULT_URL,
        help=f"Receiver WebSocket URL (default: {sender.DEFAULT_URL})",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_UI_HOST,
        help=f"Web UI bind host (default: {DEFAULT_UI_HOST}; use 0.0.0.0 for LAN devices)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_UI_PORT,
        help=f"Web UI bind port (default: {DEFAULT_UI_PORT})",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite user database path (default: {DEFAULT_DB_PATH.name})",
    )
    parser.add_argument(
        "--registration",
        choices=("invite", "open"),
        default="invite",
        help="Registration policy after first admin account is created (default: invite).",
    )
    parser.add_argument(
        "--create-invite",
        action="store_true",
        help="Generate a single-use invite code in users.db, print it, and exit.",
    )
    parser.add_argument(
        "--list-users",
        action="store_true",
        help="List registered handles and roles in users.db and exit.",
    )
    parser.add_argument(
        "--reset-password",
        metavar="HANDLE",
        default=None,
        help="Interactively reset the password for HANDLE in users.db and exit.",
    )
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        help="Do not auto-start local receiver.py if localhost port is closed.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the default web browser automatically.",
    )
    parser.add_argument(
        "--input-device",
        type=int,
        default=None,
        help="Optional sounddevice input device index.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    auth = AuthStore(args.db, registration_mode=args.registration)

    if args.create_invite:
        invite = auth.create_invite(admin_uid=None, max_uses=1, expires_hours=24.0)
        print(f"Invite code (1 use, 24h): {invite['code']}")
        auth.close()
        return

    if args.list_users:
        users = auth.list_users()
        if not users:
            print("No registered users found.")
        else:
            for u in users:
                status = "active" if u["is_active"] else "disabled"
                print(f"{u['handle']} ({u['display_name']}) | role={u['role']} | {status}")
        auth.close()
        return

    if args.reset_password is not None:
        try:
            new_pw = getpass.getpass(f"New password for {args.reset_password} (min 6 chars): ")
            confirm_pw = getpass.getpass("Confirm new password: ")
            if new_pw != confirm_pw:
                print("Passwords did not match.", file=sys.stderr)
                sys.exit(1)
            updated = auth.reset_password(args.reset_password, new_pw)
            print(f"Password updated for {updated['handle']} (role={updated['role']}).")
        except AuthError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            auth.close()
        return

    if not UI_HTML_PATH.exists():
        auth.close()
        raise FileNotFoundError(f"Missing UI template at {UI_HTML_PATH}")

    parsed = urlparse(args.url)
    ws_host = parsed.hostname or "127.0.0.1"
    ws_port = parsed.port or 8765

    local_proc: subprocess.Popen | None = None
    if not args.no_autostart and ws_host in ("127.0.0.1", "localhost") and not is_port_open(ws_host, ws_port):
        local_proc = sender.start_local_receiver(args.url)

    clips = AudioClipStore()
    room = ChatRoomStore()
    bridge = VoiceBridge(args.url, input_device=args.input_device)
    stop_event = threading.Event()
    httpd = QuietThreadingHTTPServer(
        (args.host, args.port),
        make_handler(bridge, clips, room, auth, stop_event),
    )

    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    ui_url = f"http://{display_host}:{args.port}"
    print(f"Voice Chat UI running at {ui_url} (receiver: {args.url})")
    print(f"User registry: {args.db} (registration={args.registration})")
    if not auth.has_users():
        print("First-time setup: the first registered user becomes Admin.")
    print("Press Ctrl+C to stop.")

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(ui_url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Voice Chat UI...")
    finally:
        stop_event.set()
        httpd.server_close()
        bridge.close()
        auth.close()
        if local_proc is not None and local_proc.poll() is None:
            local_proc.terminate()
            try:
                local_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                local_proc.kill()


if __name__ == "__main__":
    main()
