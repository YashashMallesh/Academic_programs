"""Local web chatting UI for Piper TTS and faster-whisper STT without altering sender.py or receiver.py."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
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

UI_HTML_PATH = Path(__file__).resolve().parent / "chat_ui.html"
DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8080
MAX_CLIPS = 100
MAX_MESSAGES = 200
PRESENCE_TTL_SECONDS = 25.0

AVATAR_COLORS = (
    "#38bdf8",
    "#34d399",
    "#f472b6",
    "#a78bfa",
    "#fbbf24",
    "#fb7185",
    "#2dd4bf",
    "#60a5fa",
)


def short_tag_for(device_id: str) -> str:
    digest = hashlib.sha1(device_id.encode("utf-8")).hexdigest()
    return f"#{digest[:4]}"


def color_for(device_id: str) -> str:
    idx = int(hashlib.sha1(device_id.encode("utf-8")).hexdigest()[:8], 16) % len(AVATAR_COLORS)
    return AVATAR_COLORS[idx]


def sanitize_handle(raw: str, fallback_tag: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]", "", raw.strip().lstrip("@"))[:24]
    if not cleaned:
        cleaned = f"user_{fallback_tag[1:]}"
    return f"@{cleaned.lower()}"


def sanitize_label(raw: str, user_agent: str) -> str:
    cleaned = raw.strip()[:32]
    if cleaned:
        return cleaned
    ua = user_agent.lower()
    if "android" in ua:
        return "Android"
    if "iphone" in ua or "ipad" in ua:
        return "iOS"
    if "windows" in ua:
        return "Windows Browser"
    if "mac os" in ua or "macintosh" in ua:
        return "macOS Browser"
    if "linux" in ua:
        return "Linux Browser"
    return "Web Client"


class AudioClipStore:
    """Thread-safe bounded in-memory store for WAV clips served to the chat UI."""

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
    """Tracks active user/device identities and shared/direct chat messages."""

    def __init__(self, max_messages: int = MAX_MESSAGES) -> None:
        self._cond = threading.Condition()
        self._users: dict[str, dict[str, Any]] = {}
        self._messages: list[dict[str, Any]] = []
        self._next_msg_id = 1
        self._version = 0
        self._max_messages = max_messages

    def _prune_locked(self, now: float) -> bool:
        stale = [
            uid
            for uid, info in self._users.items()
            if now - info["last_seen_ts"] > PRESENCE_TTL_SECONDS
        ]
        for uid in stale:
            del self._users[uid]
        return bool(stale)

    def _public_user(self, info: dict[str, Any]) -> dict[str, Any]:
        return {
            "device_id": info["device_id"],
            "handle": info["handle"],
            "short_tag": info["short_tag"],
            "device_label": info["device_label"],
            "color": info["color"],
            "client_ip": info["client_ip"],
        }

    def upsert_user(
        self,
        device_id: str,
        handle: str,
        device_label: str,
        client_ip: str,
        user_agent: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        clean_id = (device_id or "").strip()[:64] or uuid.uuid4().hex
        tag = short_tag_for(clean_id)
        norm_handle = sanitize_handle(handle, tag)
        norm_label = sanitize_label(device_label, user_agent)
        now = time.monotonic()

        with self._cond:
            self._prune_locked(now)
            existing = self._users.get(clean_id)
            record = {
                "device_id": clean_id,
                "handle": norm_handle,
                "short_tag": tag,
                "device_label": norm_label,
                "color": color_for(clean_id),
                "client_ip": client_ip,
                "last_seen_ts": now,
            }
            changed = existing is None or any(
                existing[k] != record[k] for k in ("handle", "device_label", "client_ip")
            )
            self._users[clean_id] = record
            users = self._list_users_locked()
            if changed:
                self._version += 1
                self._cond.notify_all()
            return self._public_user(record), users

    def remove_user(self, device_id: str) -> None:
        if not device_id:
            return
        with self._cond:
            if device_id in self._users:
                del self._users[device_id]
                self._version += 1
                self._cond.notify_all()

    def _list_users_locked(self) -> list[dict[str, Any]]:
        ordered = sorted(
            self._users.values(),
            key=lambda u: (u["handle"], u["short_tag"]),
        )
        return [self._public_user(u) for u in ordered]

    def list_users(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._cond:
            if self._prune_locked(now):
                self._version += 1
                self._cond.notify_all()
            return self._list_users_locked()

    def resolve_sender(self, device_id: str | None, client_ip: str) -> dict[str, Any]:
        if device_id:
            with self._cond:
                found = self._users.get(device_id)
                if found is not None:
                    return self._public_user(found)
            tag = short_tag_for(device_id)
            return {
                "device_id": device_id,
                "handle": sanitize_handle("", tag),
                "short_tag": tag,
                "device_label": "Web Client",
                "color": color_for(device_id),
                "client_ip": client_ip,
            }

        anon_id = f"anon-{client_ip}"
        tag = short_tag_for(anon_id)
        return {
            "device_id": anon_id,
            "handle": "@guest",
            "short_tag": tag,
            "device_label": "API Client",
            "color": color_for(anon_id),
            "client_ip": client_ip,
        }

    def add_message(
        self,
        kind: str,
        sender_info: dict[str, Any],
        text: str = "",
        summary: str = "",
        audio_url: str | None = None,
        stats: str = "",
        recipient_id: str | None = None,
    ) -> dict[str, Any]:
        clean_recipient = recipient_id.strip() if recipient_id else None
        with self._cond:
            recipient_info = None
            if clean_recipient and clean_recipient in self._users:
                recipient_info = self._public_user(self._users[clean_recipient])
            elif clean_recipient:
                tag = short_tag_for(clean_recipient)
                recipient_info = {
                    "device_id": clean_recipient,
                    "handle": sanitize_handle("", tag),
                    "short_tag": tag,
                    "device_label": "Offline",
                    "color": color_for(clean_recipient),
                    "client_ip": "",
                }

            msg = {
                "id": self._next_msg_id,
                "kind": kind,
                "sender": sender_info,
                "recipient": recipient_info,
                "recipient_id": clean_recipient,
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
    def _visible_to(msg: dict[str, Any], viewer_id: str | None) -> bool:
        recipient_id = msg.get("recipient_id")
        if not recipient_id:
            return True
        if not viewer_id:
            return False
        sender_id = (msg.get("sender") or {}).get("device_id")
        return viewer_id == sender_id or viewer_id == recipient_id

    def snapshot(self, viewer_id: str | None = None, since_id: int = 0) -> dict[str, Any]:
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            messages = [
                m
                for m in self._messages
                if m["id"] > since_id and self._visible_to(m, viewer_id)
            ]
            return {
                "version": self._version,
                "users": self._list_users_locked(),
                "messages": messages,
            }

    def wait_for_change(self, last_version: int, timeout: float = 1.0) -> int:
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
    stop_event: threading.Event,
) -> type[BaseHTTPRequestHandler]:
    """Build an HTTP request handler bound to the bridge, clip store, and multi-user room."""

    class ChatUIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else "127.0.0.1"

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

            if path == "/api/status":
                status = bridge.status()
                status["users_count"] = len(room.list_users())
                self._send_json(HTTPStatus.OK, status)
                return

            if path == "/api/users":
                self._send_json(HTTPStatus.OK, {"ok": True, "users": room.list_users()})
                return

            if path == "/api/room":
                viewer_id = (query.get("device_id") or [None])[0]
                since_raw = (query.get("since") or ["0"])[0]
                try:
                    since_id = int(since_raw)
                except ValueError:
                    since_id = 0
                snap = room.snapshot(viewer_id=viewer_id, since_id=since_id)
                self._send_json(HTTPStatus.OK, {"ok": True, **snap})
                return

            if path == "/api/events":
                viewer_id = (query.get("device_id") or [None])[0]
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                last_msg_id = 0
                last_version = -1
                try:
                    while not stop_event.is_set():
                        snap = room.snapshot(viewer_id=viewer_id, since_id=last_msg_id)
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
                        last_version = room.wait_for_change(last_version, timeout=10.0)
                        # Ensure any newly arrived messages are pushed on next iteration
                        if last_version != snap["version"]:
                            last_version = -1
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            if path.startswith("/api/audio/") and path.endswith(".wav"):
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

            try:
                raw = self._read_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/presence":
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    device_id = str(data.get("device_id", "")).strip()
                    handle = str(data.get("handle", ""))
                    device_label = str(data.get("device_label", ""))
                    me, users = room.upsert_user(
                        device_id=device_id,
                        handle=handle,
                        device_label=device_label,
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "user": me, "users": users})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/presence/leave":
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    room.remove_user(str(data.get("device_id", "")).strip())
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/config":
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

            if path == "/api/chat":
                try:
                    data = json.loads(raw.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if not text:
                        raise ValueError("Message cannot be empty.")
                    device_id = data.get("device_id")
                    recipient_id = data.get("recipient_id")
                    sender_info = room.resolve_sender(device_id, self._client_ip())
                    msg = room.add_message(
                        kind="chat",
                        sender_info=sender_info,
                        text=text,
                        recipient_id=recipient_id,
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/tts":
                try:
                    data = json.loads(raw.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if not text:
                        raise ValueError("Text cannot be empty.")
                    play_on = str(data.get("play_on", "sender"))
                    if play_on not in ("sender", "receiver", "both"):
                        raise ValueError("Invalid play_on value.")
                    play_local = bool(data.get("play_local", False))
                    device_id = data.get("device_id")
                    recipient_id = data.get("recipient_id")

                    result = bridge.tts(text, play_on=play_on, play_local=play_local, clips=clips)
                    sender_info = room.resolve_sender(device_id, self._client_ip())
                    stats = f"Duration: {result.get('duration')}s • Synth: {result.get('synth_ms')}ms • Target: {play_on}"
                    msg = room.add_message(
                        kind="tts",
                        sender_info=sender_info,
                        text=text,
                        summary="Played on receiver speaker" if play_on == "receiver" else "Synthesized speech",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_id=recipient_id,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/stt":
                try:
                    if not raw:
                        raise ValueError("Empty audio payload.")
                    device_id = self.headers.get("X-Device-Id")
                    recipient_id = self.headers.get("X-Recipient-Id")
                    result = bridge.stt(raw, clips=clips)
                    sender_info = room.resolve_sender(device_id, self._client_ip())
                    stats = (
                        f"Language: {result.get('language')} • "
                        f"Duration: {result.get('duration')}s • "
                        f"STT: {result.get('transcribe_ms')}ms"
                    )
                    msg = room.add_message(
                        kind="stt",
                        sender_info=sender_info,
                        text=result.get("text") or "(no speech detected)",
                        summary="Transcribed voice message",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_id=recipient_id,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/rec":
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    seconds = float(data.get("seconds", 4.0))
                    if seconds <= 0 or seconds > 60:
                        raise ValueError("Duration must be between 0 and 60 seconds.")
                    device_id = data.get("device_id")
                    recipient_id = data.get("recipient_id")
                    result = bridge.rec(seconds, clips=clips)
                    sender_info = room.resolve_sender(device_id, self._client_ip())
                    stats = (
                        f"Language: {result.get('language')} • "
                        f"Duration: {result.get('duration')}s • "
                        f"STT: {result.get('transcribe_ms')}ms"
                    )
                    msg = room.add_message(
                        kind="stt",
                        sender_info=sender_info,
                        text=result.get("text") or "(no speech detected)",
                        summary=f"Recorded via sounddevice ({seconds:g}s)",
                        audio_url=result.get("audio_url"),
                        stats=stats,
                        recipient_id=recipient_id,
                    )
                    self._send_json(HTTPStatus.OK, {**result, "message": msg})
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
        description="Launch a local web chatting UI for Piper TTS and faster-whisper STT."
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
    if not UI_HTML_PATH.exists():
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
        make_handler(bridge, clips, room, stop_event),
    )

    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    ui_url = f"http://{display_host}:{args.port}"
    print(f"Voice Chat UI running at {ui_url} (receiver: {args.url})")
    print("Open a second browser tab to simulate two separate users/devices.")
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
        if local_proc is not None and local_proc.poll() is None:
            local_proc.terminate()
            try:
                local_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                local_proc.kill()


if __name__ == "__main__":
    main()
