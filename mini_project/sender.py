"""Lightweight WebSocket sender client for remote TTS and STT."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import socket
import subprocess
import sys
import time
import wave
from pathlib import Path
from urllib.parse import urlparse

import sounddevice as sd
import websockets

DEFAULT_URL = "ws://127.0.0.1:8765"
STT_SAMPLE_RATE = 16000
STT_CHANNELS = 1
STT_SAMPLE_WIDTH = 2  # 16-bit signed PCM
MAX_WS_MESSAGE_BYTES = 32 * 1024 * 1024  # 32 MiB


def pcm_to_wav_bytes(
    pcm_bytes: bytes,
    sample_rate: int = STT_SAMPLE_RATE,
    channels: int = STT_CHANNELS,
    sample_width: int = STT_SAMPLE_WIDTH,
) -> bytes:
    """Wrap raw PCM bytes into a standard WAV container in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def play_wav_bytes(wav_bytes: bytes) -> None:
    """Play WAV audio bytes using sounddevice.RawOutputStream (no numpy needed)."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        pcm_bytes = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")
    if not pcm_bytes:
        return

    with sd.RawOutputStream(
        samplerate=framerate,
        channels=channels,
        dtype="int16",
    ) as stream:
        stream.write(pcm_bytes)


def record_fixed_wav(seconds: float, input_device: int | None = None) -> bytes:
    """Record audio from the microphone for a fixed duration and return WAV bytes."""
    if seconds <= 0:
        raise ValueError("Recording duration must be positive.")

    frames_needed = int(round(seconds * STT_SAMPLE_RATE))
    chunks: list[bytes] = []

    with sd.RawInputStream(
        samplerate=STT_SAMPLE_RATE,
        channels=STT_CHANNELS,
        dtype="int16",
        device=input_device,
    ) as stream:
        remaining = frames_needed
        block_frames = min(1024, remaining)
        while remaining > 0:
            to_read = min(block_frames, remaining)
            data, overflowed = stream.read(to_read)
            if overflowed:
                print("[warn] Mic input overflowed", file=sys.stderr)
            chunks.append(bytes(data))
            remaining -= to_read

    return pcm_to_wav_bytes(b"".join(chunks))


async def record_until_enter_wav(input_device: int | None = None) -> bytes:
    """Record audio from the microphone until the user presses Enter."""
    chunks: list[bytes] = []
    loop = asyncio.get_running_loop()

    def callback(indata, frames, time_info, status) -> None:
        if status:
            print(f"[warn] Mic status: {status}", file=sys.stderr)
        chunks.append(bytes(indata))

    with sd.RawInputStream(
        samplerate=STT_SAMPLE_RATE,
        channels=STT_CHANNELS,
        dtype="int16",
        device=input_device,
        callback=callback,
    ):
        await loop.run_in_executor(None, input, "Recording... press Enter to stop > ")

    return pcm_to_wav_bytes(b"".join(chunks))


async def receive_tts_response(
    websocket: websockets.ClientConnection,
    play_audio: bool = True,
    save_wav: Path | None = None,
) -> dict:
    """Receive optional WAV frame followed by JSON status frame for a TTS request."""
    pending_wav: bytes | None = None
    while True:
        reply = await websocket.recv()
        if isinstance(reply, (bytes, bytearray)):
            pending_wav = bytes(reply)
            continue

        data = json.loads(reply)
        if data.get("type") == "error":
            raise RuntimeError(data.get("message", "Unknown server error"))

        if data.get("type") == "tts_result":
            if pending_wav is not None:
                if save_wav is not None:
                    save_wav.write_bytes(pending_wav)
                if play_audio:
                    await asyncio.to_thread(play_wav_bytes, pending_wav)
            return data


async def send_tts(
    websocket: websockets.ClientConnection,
    text: str,
    play_on: str = "sender",
    play_audio: bool = True,
    save_wav: Path | None = None,
) -> dict:
    """Send a TTS request and handle the response."""
    await websocket.send(json.dumps({"type": "tts", "text": text, "play_on": play_on}))
    return await receive_tts_response(websocket, play_audio=play_audio, save_wav=save_wav)


async def send_stt_wav(websocket: websockets.ClientConnection, wav_bytes: bytes) -> dict:
    """Send WAV audio bytes to the receiver and return the STT JSON response."""
    await websocket.send(wav_bytes)
    while True:
        reply = await websocket.recv()
        if isinstance(reply, (bytes, bytearray)):
            continue
        data = json.loads(reply)
        if data.get("type") == "error":
            raise RuntimeError(data.get("message", "Unknown server error"))
        if data.get("type") == "stt_result":
            return data


def print_help() -> None:
    print(
        "\nCommands:\n"
        "  tts <text>      Synthesize <text> on receiver and play here (default if no command prefix)\n"
        "  say <text>      Synthesize <text> and play on receiver's speaker\n"
        "  both <text>     Synthesize <text> and play on both devices\n"
        "  rec [seconds]   Record mic (fixed seconds, or press Enter to stop) -> transcribe on receiver\n"
        "  wav <path>      Send a local .wav file -> transcribe on receiver\n"
        "  help            Show this help\n"
        "  quit            Exit\n"
    )


async def interactive_loop(
    websocket: websockets.ClientConnection,
    input_device: int | None = None,
    no_play: bool = False,
) -> None:
    """Run an interactive terminal session for TTS and STT."""
    print_help()
    while True:
        try:
            line = await asyncio.to_thread(input, "voice> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break

        raw = line.strip()
        if not raw:
            continue

        lower = raw.lower()
        if lower in ("quit", "exit", "q"):
            break
        if lower in ("help", "?"):
            print_help()
            continue

        try:
            if lower == "rec" or lower.startswith("rec ") or lower == "stt" or lower.startswith("stt "):
                parts = raw.split(maxsplit=1)
                if len(parts) == 2:
                    seconds = float(parts[1])
                    print(f"Recording for {seconds:.1f}s...")
                    wav_bytes = await asyncio.to_thread(record_fixed_wav, seconds, input_device)
                else:
                    wav_bytes = await record_until_enter_wav(input_device)

                print(f"Sending {len(wav_bytes)} bytes for transcription...")
                res = await send_stt_wav(websocket, wav_bytes)
                print(
                    f"[STT | {res.get('language')} | {res.get('duration')}s -> {res.get('transcribe_ms')}ms] "
                    f"{res.get('text') or '(no speech detected)'}"
                )

            elif lower.startswith("wav "):
                wav_path = Path(raw[4:].strip().strip('"').strip("'"))
                if not wav_path.exists():
                    print(f"[error] File not found: {wav_path}")
                    continue
                wav_bytes = wav_path.read_bytes()
                res = await send_stt_wav(websocket, wav_bytes)
                print(
                    f"[STT | {res.get('language')} | {res.get('duration')}s -> {res.get('transcribe_ms')}ms] "
                    f"{res.get('text') or '(no speech detected)'}"
                )

            elif lower.startswith("say "):
                text = raw[4:].strip()
                res = await send_tts(websocket, text, play_on="receiver", play_audio=False)
                print(f"[TTS -> receiver | {res.get('duration')}s | {res.get('synth_ms')}ms]")

            elif lower.startswith("both "):
                text = raw[5:].strip()
                res = await send_tts(websocket, text, play_on="both", play_audio=not no_play)
                print(f"[TTS -> both | {res.get('duration')}s | {res.get('synth_ms')}ms]")

            else:
                text = raw[4:].strip() if lower.startswith("tts ") else raw
                res = await send_tts(websocket, text, play_on="sender", play_audio=not no_play)
                print(f"[TTS -> sender | {res.get('duration')}s | {res.get('synth_ms')}ms]")

        except sd.PortAudioError as exc:
            print(f"[audio error] {exc}")
        except Exception as exc:
            print(f"[error] {exc}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lightweight sender client for remote TTS and STT over WebSocket."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Receiver WebSocket URL (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Start receiver.py automatically on localhost for single-terminal testing.",
    )
    parser.add_argument(
        "--tts",
        default=None,
        help="Send a one-shot TTS text request and exit.",
    )
    parser.add_argument(
        "--play-on",
        choices=("sender", "receiver", "both"),
        default="sender",
        help="Where TTS audio should be played (default: sender).",
    )
    parser.add_argument(
        "--save-wav",
        type=Path,
        default=None,
        help="Optional path to save received TTS WAV audio.",
    )
    parser.add_argument(
        "--no-play",
        action="store_true",
        help="Skip local audio playback (useful on headless terminals).",
    )
    parser.add_argument(
        "--rec",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Record SECONDS from microphone, send for STT, print transcript, and exit.",
    )
    parser.add_argument(
        "--wav",
        type=Path,
        default=None,
        help="Send an existing WAV file for STT, print transcript, and exit.",
    )
    parser.add_argument(
        "--input-device",
        type=int,
        default=None,
        help="Optional sounddevice input device index.",
    )
    return parser.parse_args()


async def run_client(args: argparse.Namespace) -> None:
    print(f"Connecting to {args.url} ...")
    async with websockets.connect(args.url, max_size=MAX_WS_MESSAGE_BYTES) as websocket:
        print("Connected!")

        if args.tts is not None:
            res = await send_tts(
                websocket,
                args.tts,
                play_on=args.play_on,
                play_audio=not args.no_play,
                save_wav=args.save_wav,
            )
            print(
                f"TTS ok: play_on={res.get('play_on')}, "
                f"duration={res.get('duration')}s, synth={res.get('synth_ms')}ms"
            )
            return

        if args.wav is not None:
            wav_bytes = args.wav.read_bytes()
            res = await send_stt_wav(websocket, wav_bytes)
            print(
                f"STT [{res.get('language')} | {res.get('duration')}s -> {res.get('transcribe_ms')}ms]: "
                f"{res.get('text')}"
            )
            return

        if args.rec is not None:
            print(f"Recording for {args.rec:.1f}s...")
            wav_bytes = await asyncio.to_thread(record_fixed_wav, args.rec, args.input_device)
            res = await send_stt_wav(websocket, wav_bytes)
            print(
                f"STT [{res.get('language')} | {res.get('duration')}s -> {res.get('transcribe_ms')}ms]: "
                f"{res.get('text')}"
            )
            return

        await interactive_loop(websocket, input_device=args.input_device, no_play=args.no_play)


def start_local_receiver(url: str) -> subprocess.Popen:
    """Launch receiver.py on localhost and wait until its WebSocket port accepts connections."""
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    receiver_path = Path(__file__).resolve().parent / "receiver.py"
    if not receiver_path.exists():
        raise FileNotFoundError(f"Cannot find {receiver_path} for --local mode.")

    print(f"Starting local receiver on {host}:{port} ...")
    proc = subprocess.Popen(
        [sys.executable, str(receiver_path), "--host", host, "--port", str(port)],
        stdout=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Local receiver exited early (code {proc.returncode}).")
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return proc
        except OSError:
            time.sleep(0.3)

    proc.terminate()
    raise TimeoutError(f"Timed out waiting for local receiver on {host}:{port}")


def main() -> None:
    args = parse_args()
    local_proc: subprocess.Popen | None = None
    try:
        if args.local:
            local_proc = start_local_receiver(args.url)
        asyncio.run(run_client(args))
    except KeyboardInterrupt:
        print("\nDisconnected.")
    finally:
        if local_proc is not None and local_proc.poll() is None:
            local_proc.terminate()
            try:
                local_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                local_proc.kill()


if __name__ == "__main__":
    main()
