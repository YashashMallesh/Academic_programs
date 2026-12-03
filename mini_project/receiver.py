"""WebSocket receiver server running Piper TTS and faster-whisper STT locally."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import socket
import time
import wave
from pathlib import Path

import numpy as np
import sounddevice as sd
import websockets
from faster_whisper import WhisperModel
from piper.voice import PiperVoice

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("receiver")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_VOICE = Path(__file__).resolve().parent / "en_US-lessac-medium.onnx"
DEFAULT_WHISPER_MODEL = "base"
MAX_WS_MESSAGE_BYTES = 32 * 1024 * 1024  # 32 MiB


def get_local_ips() -> list[str]:
    """Return non-loopback IPv4 addresses for display on startup."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    return ips or ["127.0.0.1"]


def synthesize_wav(voice: PiperVoice, text: str) -> tuple[bytes, int, float]:
    """Synthesize text into a WAV byte buffer using Piper."""
    pcm_chunks: list[bytes] = []
    sample_rate = voice.config.sample_rate
    sample_width = 2
    channels = 1

    for chunk in voice.synthesize(text):
        sample_rate = chunk.sample_rate
        sample_width = chunk.sample_width
        channels = chunk.sample_channels
        pcm_chunks.append(chunk.audio_int16_bytes)

    pcm_data = b"".join(pcm_chunks)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_data)

    total_frames = len(pcm_data) // (sample_width * channels) if pcm_data else 0
    duration = total_frames / sample_rate if sample_rate else 0.0
    return buf.getvalue(), sample_rate, duration


def play_wav_bytes(wav_bytes: bytes) -> None:
    """Play WAV audio bytes on the local output device."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        pcm_bytes = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError(f"Unsupported WAV sample width for playback: {sampwidth} bytes")
    if not pcm_bytes:
        return

    with sd.RawOutputStream(
        samplerate=framerate,
        channels=channels,
        dtype="int16",
    ) as stream:
        stream.write(pcm_bytes)


def wav_bytes_to_whisper_array(wav_bytes: bytes) -> tuple[np.ndarray, float]:
    """Decode WAV bytes into a 16 kHz mono float32 numpy array for faster-whisper."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw_frames = wf.readframes(nframes)

    if not raw_frames:
        return np.zeros(0, dtype=np.float32), 0.0

    if sampwidth == 1:
        audio = (np.frombuffer(raw_frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        audio = np.frombuffer(raw_frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 4:
        audio = np.frombuffer(raw_frames, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)

    duration = len(audio) / framerate if framerate else 0.0

    target_rate = 16000
    if framerate != target_rate and len(audio) > 1:
        new_length = max(1, int(round(len(audio) * target_rate / framerate)))
        old_idx = np.linspace(0.0, len(audio) - 1, num=len(audio))
        new_idx = np.linspace(0.0, len(audio) - 1, num=new_length)
        audio = np.interp(new_idx, old_idx, audio).astype(np.float32)

    return np.ascontiguousarray(audio, dtype=np.float32), duration


def transcribe_audio(
    model: WhisperModel,
    audio: np.ndarray,
    language: str | None = None,
) -> tuple[str, str]:
    """Transcribe a 16 kHz mono float32 array with faster-whisper."""
    if audio.size == 0:
        return "", language or "unknown"

    segments, info = model.transcribe(
        audio,
        language=language,
        beam_size=5,
        vad_filter=False,
    )
    text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
    detected_lang = getattr(info, "language", None) or language or "unknown"
    return text, detected_lang


class VoiceReceiverServer:
    """Handles TTS and STT requests from WebSocket clients."""

    def __init__(
        self,
        piper_voice: PiperVoice,
        whisper_model: WhisperModel,
        default_language: str | None = None,
    ) -> None:
        self.piper_voice = piper_voice
        self.whisper_model = whisper_model
        self.default_language = default_language
        self._inference_lock = asyncio.Lock()

    async def handle_client(self, websocket: websockets.ServerConnection) -> None:
        peer = websocket.remote_address
        logger.info("Client connected: %s", peer)
        try:
            async for message in websocket:
                if isinstance(message, str):
                    await self._handle_text_message(websocket, message)
                elif isinstance(message, (bytes, bytearray)):
                    await self._handle_audio_message(websocket, bytes(message))
        except websockets.ConnectionClosed as exc:
            logger.info("Client disconnected (%s): code=%s", peer, exc.code)
        except Exception:
            logger.exception("Unexpected error handling client %s", peer)

    async def _handle_text_message(
        self, websocket: websockets.ServerConnection, raw: str
    ) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            await self._send_error(websocket, f"Invalid JSON: {exc}")
            return

        msg_type = payload.get("type")
        if msg_type == "ping":
            await websocket.send(json.dumps({"type": "pong"}))
            return

        if msg_type != "tts":
            await self._send_error(websocket, f"Unsupported message type: {msg_type!r}")
            return

        text = str(payload.get("text", "")).strip()
        if not text:
            await self._send_error(websocket, "TTS text cannot be empty.")
            return

        play_on = payload.get("play_on", "sender")
        if play_on not in ("sender", "receiver", "both"):
            await self._send_error(
                websocket, f"Invalid play_on value {play_on!r}; use sender, receiver, or both."
            )
            return

        logger.info("TTS request (%s): %r", play_on, text)
        t0 = time.perf_counter()
        async with self._inference_lock:
            wav_bytes, sample_rate, duration = await asyncio.to_thread(
                synthesize_wav, self.piper_voice, text
            )
        synth_ms = round((time.perf_counter() - t0) * 1000, 1)

        if play_on in ("sender", "both"):
            await websocket.send(wav_bytes)

        if play_on in ("receiver", "both"):
            await asyncio.to_thread(play_wav_bytes, wav_bytes)

        await websocket.send(
            json.dumps(
                {
                    "type": "tts_result",
                    "ok": True,
                    "text": text,
                    "play_on": play_on,
                    "sample_rate": sample_rate,
                    "duration": round(duration, 2),
                    "synth_ms": synth_ms,
                }
            )
        )

    async def _handle_audio_message(
        self, websocket: websockets.ServerConnection, wav_bytes: bytes
    ) -> None:
        logger.info("STT request: received %d bytes", len(wav_bytes))
        t0 = time.perf_counter()
        try:
            audio, duration = await asyncio.to_thread(
                wav_bytes_to_whisper_array, wav_bytes
            )
            async with self._inference_lock:
                text, lang = await asyncio.to_thread(
                    transcribe_audio, self.whisper_model, audio, self.default_language
                )
        except Exception as exc:
            logger.exception("STT failed")
            await self._send_error(websocket, f"STT failed: {exc}")
            return

        transcribe_ms = round((time.perf_counter() - t0) * 1000, 1)
        logger.info("STT result [%s, %.2fs -> %.1fms]: %r", lang, duration, transcribe_ms, text)
        await websocket.send(
            json.dumps(
                {
                    "type": "stt_result",
                    "ok": True,
                    "text": text,
                    "language": lang,
                    "duration": round(duration, 2),
                    "transcribe_ms": transcribe_ms,
                }
            )
        )

    @staticmethod
    async def _send_error(websocket: websockets.ServerConnection, message: str) -> None:
        await websocket.send(json.dumps({"type": "error", "ok": False, "message": message}))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Receiver server hosting Piper TTS and faster-whisper STT over WebSocket."
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Listen on all LAN interfaces (0.0.0.0) instead of localhost only.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--voice",
        type=Path,
        default=DEFAULT_VOICE,
        help=f"Path to Piper .onnx voice model (default: {DEFAULT_VOICE.name})",
    )
    parser.add_argument(
        "--whisper-model",
        default=DEFAULT_WHISPER_MODEL,
        help=f"faster-whisper model name or path (default: {DEFAULT_WHISPER_MODEL})",
    )
    parser.add_argument(
        "--device",
        default="cpu",
        help="CTranslate2 device: cpu, cuda, or auto (default: cpu)",
    )
    parser.add_argument(
        "--compute-type",
        default="int8",
        help="CTranslate2 compute type: int8, float16, float32, default (default: int8)",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Optional ISO language code for Whisper (e.g. en); auto-detect if omitted.",
    )
    return parser.parse_args()


async def run_server(args: argparse.Namespace) -> None:
    voice_path = args.voice.resolve()
    if not voice_path.exists():
        raise FileNotFoundError(
            f"Piper voice model not found at {voice_path}.\n"
            "Download it with: python -m piper.download_voices en_US-lessac-medium"
        )

    logger.info("Loading Piper voice from %s ...", voice_path)
    piper_voice = PiperVoice.load(voice_path)

    logger.info(
        "Loading faster-whisper model %r (device=%s, compute_type=%s) ...",
        args.whisper_model,
        args.device,
        args.compute_type,
    )
    whisper_model = WhisperModel(
        args.whisper_model,
        device=args.device,
        compute_type=args.compute_type,
    )

    server = VoiceReceiverServer(
        piper_voice=piper_voice,
        whisper_model=whisper_model,
        default_language=args.language,
    )

    host = "0.0.0.0" if args.lan else args.host
    async with websockets.serve(
        server.handle_client,
        host,
        args.port,
        max_size=MAX_WS_MESSAGE_BYTES,
    ):
        logger.info("Receiver ready on ws://%s:%d", host, args.port)
        if host == "0.0.0.0":
            for ip in get_local_ips():
                logger.info("Connect sender using: python sender.py --url ws://%s:%d", ip, args.port)
        else:
            logger.info("Connect sender using: python sender.py --url ws://%s:%d", host, args.port)
        await asyncio.Future()  # run until interrupted


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run_server(args))
    except KeyboardInterrupt:
        logger.info("Shutting down receiver.")


if __name__ == "__main__":
    main()
