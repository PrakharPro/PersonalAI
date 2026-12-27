from __future__ import annotations

import asyncio
import base64
from collections import deque
import ctypes
import ctypes.wintypes as wt
import html
import io
import logging
import math
import os
import queue
import re
import struct
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Final

logger = logging.getLogger(__name__)

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_MD_SYNTAX_RE = re.compile(r"(?:^|\n)\s{0,3}(?:#{1,6}\s+|[-*+]\s+|\d+\.\s+)|[*_~]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n{2,}")

# Curated Voice Presets for Kiri v6 Studio & Voice Switcher
VOICE_PRESETS: Final[dict[str, dict[str, Any]]] = {
    "aria": {
        "voice": "en-US-AriaNeural",
        "rate": 0,
        "pitch": 0,
        "label": "Aria (Balanced US)",
        "style": "crisp, natural assistant",
    },
    "jenny": {
        "voice": "en-US-JennyNeural",
        "rate": -3,
        "pitch": 2,
        "label": "Jenny (Warm US)",
        "style": "friendly, warm companion",
    },
    "guy": {
        "voice": "en-US-GuyNeural",
        "rate": 2,
        "pitch": -2,
        "label": "Guy (Clear US)",
        "style": "direct, analytical partner",
    },
    "sonia": {
        "voice": "en-GB-SoniaNeural",
        "rate": -2,
        "pitch": 0,
        "label": "Sonia (Refined UK)",
        "style": "composed British narrator",
    },
    "ryan": {
        "voice": "en-GB-RyanNeural",
        "rate": 4,
        "pitch": -2,
        "label": "Ryan (Dynamic UK)",
        "style": "energetic British copilot",
    },
    "steffan": {
        "voice": "en-US-SteffanNeural",
        "rate": 0,
        "pitch": -3,
        "label": "Steffan (Studio US)",
        "style": "calm studio baritone",
    },
}

_WHISPER_MODEL_CACHE: dict[str, Any] = {}
_WHISPER_LOCK = threading.Lock()

_VOICE_MACRO_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "snip_screen",
        re.compile(r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:snip\s+(?:the\s+)?screen|screen\s*snip|take\s+a\s+snip)\.?$", flags=re.IGNORECASE),
    ),
    (
        "open_workbench",
        re.compile(r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:open\s+(?:the\s+)?workbench|show\s+workbench)\.?$", flags=re.IGNORECASE),
    ),
    (
        "new_chat",
        re.compile(r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:new\s+chat|start\s+(?:a\s+)?new\s+chat|new\s+thread)\.?$", flags=re.IGNORECASE),
    ),
    (
        "stop_speaking",
        re.compile(r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:stop\s+talking|be\s+quiet|mute\s+voice|hush)\.?$", flags=re.IGNORECASE),
    ),
    (
        "cancel_turn",
        re.compile(r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:cancel|cancel\s+that|abort|stop\s+generating)\.?$", flags=re.IGNORECASE),
    ),
    (
        "check_open_loops",
        re.compile(
            r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:check\s+(?:my\s+)?(?:open\s+loops|deadlines)|deadline\s+reminder|remind\s+me\s+of\s+(?:my\s+)?open\s+loops)\.?$",
            flags=re.IGNORECASE,
        ),
    ),
    (
        "resolve_open_loop",
        re.compile(
            r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:resolve\s+(?:the\s+)?open\s+loop|close\s+(?:the\s+)?open\s+loop|mark\s+loop\s+done|done\s+with\s+that\s+loop)\.?$",
            flags=re.IGNORECASE,
        ),
    ),
    (
        "snooze_open_loop",
        re.compile(
            r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:snooze\s+(?:the\s+)?open\s+loop|snooze\s+reminder|remind\s+me\s+later)\.?$",
            flags=re.IGNORECASE,
        ),
    ),
)


def match_voice_macro(transcript: str) -> dict[str, Any] | None:
    """Recognize crisp hands-free voice macro commands before routing to the LLM."""
    cleaned = " ".join(str(transcript or "").strip().split())
    if not cleaned or len(cleaned) > 64:
        return None
    for macro_name, pattern in _VOICE_MACRO_PATTERNS:
        if pattern.match(cleaned):
            return {"macro": macro_name, "transcript": cleaned}
    return None


def transcribe_local_whisper(wav_bytes: bytes, *, model_size: str = "base") -> str | None:
    """Optional offline faster-whisper STT backend; gracefully returns None if faster_whisper is unavailable."""
    if not wav_bytes:
        return None
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError:
        return None

    size_key = str(model_size or "base").strip().lower() or "base"
    try:
        with _WHISPER_LOCK:
            model = _WHISPER_MODEL_CACHE.get(size_key)
            if model is None:
                model = WhisperModel(size_key, device="auto", compute_type="int8")
                _WHISPER_MODEL_CACHE[size_key] = model
        segments, _info = model.transcribe(io.BytesIO(wav_bytes), beam_size=1, vad_filter=True)
        text = " ".join(str(getattr(seg, "text", "")).strip() for seg in segments).strip()
        return text or None
    except Exception as exc:
        logger.debug("Local faster-whisper transcription unavailable/failed: %s", exc)
        return None


def transcribe_wav_offline(wav_bytes: bytes, *, model_size: str = "base") -> str:
    """Transcribe WAV audio offline via faster-whisper, falling back on Windows to SAPI SpeechRecognitionEngine."""
    if not wav_bytes:
        return ""
    whisper_txt = transcribe_local_whisper(wav_bytes, model_size=model_size)
    if whisper_txt:
        return whisper_txt
    if sys.platform != "win32":
        return ""

    import subprocess

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            tmp_path = tf.name
        escaped_path = tmp_path.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Speech; "
            "$r = New-Object System.Speech.Recognition.SpeechRecognitionEngine; "
            "$r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
            f"$r.SetInputToWaveFile('{escaped_path}'); "
            "$res = $r.Recognize(); "
            "if ($res) { Write-Output $res.Text }; "
            "$r.Dispose()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception as exc:
        logger.debug("Offline Windows SAPI transcription unavailable/failed: %s", exc)
        return ""
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass


# Per-personality voice style profiles (Edge-TTS neural voice + SAPI XML rate/pitch offsets)
PERSONALITY_VOICE_STYLES: Final[dict[str, dict[str, Any]]] = {
    "normal": {"edge_voice": "en-US-AriaNeural", "rate": 0, "pitch": 0},
    "warm": {"edge_voice": "en-US-JennyNeural", "rate": -3, "pitch": 2},
    "concise": {"edge_voice": "en-US-AriaNeural", "rate": 8, "pitch": 0},
    "sweet": {"edge_voice": "en-US-JennyNeural", "rate": -5, "pitch": 4},
    "boring": {"edge_voice": "en-US-MichelleNeural", "rate": -18, "pitch": -6},
    "energetic": {"edge_voice": "en-US-AnaNeural", "rate": 16, "pitch": 8},
    "angry": {"edge_voice": "en-US-SaraNeural", "rate": 10, "pitch": 2},
    "scary": {"edge_voice": "en-GB-SoniaNeural", "rate": -15, "pitch": -10},
    "yandere": {"edge_voice": "en-US-JennyNeural", "rate": -4, "pitch": 5},
    "dangerous": {"edge_voice": "en-GB-LibbyNeural", "rate": -8, "pitch": -6},
    "pervert": {"edge_voice": "en-US-AriaNeural", "rate": -6, "pitch": 2},
}

_SAMPLE_RATE = 16000
_TTS_PCM_RATE = 24000
_CHUNK_FRAMES = 1600  # 100ms at 16kHz
_CHUNK_BYTES = _CHUNK_FRAMES * 2  # 16-bit mono
_SILENCE_RMS_FLOOR = 0.008
_VAD_MIN_SPEECH_RMS = 0.015
_VAD_MAX_SPEECH_RMS = 0.065
_VAD_BARGE_IN_RMS = 0.085
_VAD_PREROLL_CHUNKS = 3    # 300ms circular pre-roll so initial consonants are never clipped
_VAD_ONSET_CHUNKS = 2
_VAD_SILENCE_CHUNKS = 10   # ~1.0s trailing silence
_VAD_MAX_CHUNKS = 900      # 90s max utterance (was 15s!)
_VAD_MIN_SPEECH_CHUNKS = 4
_HOLD_PTT_THRESHOLD_S = 0.35
_MOD_NOREPEAT = 0x4000


def sanitize_for_speech(text: str) -> str:
    """Strip code blocks, URLs, and markdown noise so TTS speaks natural prose only."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _MD_SYNTAX_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def _pcm_rms_normalized(pcm_bytes: bytes) -> float:
    """Compute normalized RMS amplitude [0.0..1.0] for 16-bit little-endian mono PCM."""
    count = len(pcm_bytes) // 2
    if count <= 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    sq = 0.0
    for s in samples:
        sq += float(s) * float(s)
    rms = math.sqrt(sq / float(count)) / 32768.0
    return max(0.0, min(1.0, rms))


def _encode_wav_bytes(pcm_bytes: bytes, sample_rate: int = _SAMPLE_RATE) -> bytes:
    """Wrap raw 16-bit mono PCM bytes into a standard WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class SpeechStreamBuffer:
    """Accumulates streaming text deltas and emits complete prose sentences while skipping code fences."""

    def __init__(self, on_sentence: Callable[[str], None] | None = None) -> None:
        self._on_sentence = on_sentence
        self._buf: str = ""
        self._in_code_fence: bool = False
        self._emitted: list[str] = []

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += str(delta)
        out: list[str] = []

        while "```" in self._buf:
            before, after = self._buf.split("```", 1)
            if not self._in_code_fence:
                self._in_code_fence = True
                if before.strip():
                    out.extend(self._emit_prose(before))
                self._buf = after
            else:
                self._in_code_fence = False
                self._buf = after

        if self._in_code_fence:
            return out

        parts = _SENTENCE_SPLIT_RE.split(self._buf)
        if len(parts) > 1:
            for sent in parts[:-1]:
                out.extend(self._emit_prose(sent))
            self._buf = parts[-1]
        return out

    def flush(self) -> list[str]:
        if self._in_code_fence:
            self._buf = ""
            self._in_code_fence = False
            return []
        rem = self._buf
        self._buf = ""
        return self._emit_prose(rem)

    def _emit_prose(self, text: str) -> list[str]:
        clean = sanitize_for_speech(text)
        if not clean:
            return []
        self._emitted.append(clean)
        if callable(self._on_sentence):
            try:
                self._on_sentence(clean)
            except Exception:
                pass
        return [clean]


def get_voice_style(personality: str, *, rate_delta: int = 0, pitch_delta: int = 0) -> dict[str, Any]:
    key = str(personality or "normal").strip().lower()
    if key in VOICE_PRESETS:
        preset = VOICE_PRESETS[key]
        return {
            "edge_voice": str(preset["voice"]),
            "rate": max(-50, min(50, int(preset["rate"]) + int(rate_delta))),
            "pitch": max(-20, min(20, int(preset["pitch"]) + int(pitch_delta))),
        }
    base = PERSONALITY_VOICE_STYLES.get(key, PERSONALITY_VOICE_STYLES["normal"])
    return {
        "edge_voice": str(base["edge_voice"]),
        "rate": max(-50, min(50, int(base["rate"]) + int(rate_delta))),
        "pitch": max(-20, min(20, int(base["pitch"]) + int(pitch_delta))),
    }


def _mci_send(cmd: str) -> int:
    if sys.platform != "win32":
        return -1
    return int(ctypes.windll.winmm.mciSendStringW(cmd, None, 0, None))


# Pure-stdlib WinMM / ACM audio structs
class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _MPEGLAYER3WAVEFORMAT(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
        ("wID", wt.WORD),
        ("fdwFlags", wt.DWORD),
        ("nBlockSize", wt.WORD),
        ("nFramesPerBlock", wt.WORD),
        ("nCodecDelay", wt.WORD),
    ]


class _ACMSTREAMHEADER(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("cbStruct", wt.DWORD),
        ("fdwStatus", wt.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("pbSrc", ctypes.c_void_p),
        ("cbSrcLength", wt.DWORD),
        ("cbSrcLengthUsed", wt.DWORD),
        ("dwSrcUser", ctypes.c_size_t),
        ("pbDst", ctypes.c_void_p),
        ("cbDstLength", wt.DWORD),
        ("cbDstLengthUsed", wt.DWORD),
        ("dwDstUser", ctypes.c_size_t),
        ("dwReservedDriver", wt.DWORD * 10),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wt.DWORD),
        ("dwBytesRecorded", wt.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wt.DWORD),
        ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


_WHDR_DONE = 0x00000001
_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_MPEGLAYER3 = 0x0055
_WAVE_MAPPER = 0xFFFFFFFF
_ACM_STREAMCONVERTF_BLOCKALIGN = 0x00000004


def _decode_mp3_to_pcm24k_mono(mp3_bytes: bytes) -> bytes:
    """Decode in-memory Edge-TTS MP3 (24kHz 48kbps mono) directly to 16-bit PCM via Windows msacm32."""
    if sys.platform != "win32" or not mp3_bytes:
        return b""
    msacm = ctypes.windll.msacm32
    src_fmt = _MPEGLAYER3WAVEFORMAT(
        wFormatTag=_WAVE_FORMAT_MPEGLAYER3,
        nChannels=1,
        nSamplesPerSec=_TTS_PCM_RATE,
        nAvgBytesPerSec=6000,  # 48 kbps
        nBlockAlign=1,
        wBitsPerSample=0,
        cbSize=12,
        wID=1,
        fdwFlags=2,
        nBlockSize=144,
        nFramesPerBlock=1,
        nCodecDelay=0,
    )
    dst_fmt = _WAVEFORMATEX(
        wFormatTag=_WAVE_FORMAT_PCM,
        nChannels=1,
        nSamplesPerSec=_TTS_PCM_RATE,
        nAvgBytesPerSec=_TTS_PCM_RATE * 2,
        nBlockAlign=2,
        wBitsPerSample=16,
        cbSize=0,
    )
    has = wt.HANDLE()
    rc = int(msacm.acmStreamOpen(ctypes.byref(has), None, ctypes.byref(src_fmt), ctypes.byref(dst_fmt), None, 0, 0, 0))
    if rc != 0:
        return b""

    try:
        src_len = len(mp3_bytes)
        src_buf = ctypes.create_string_buffer(mp3_bytes, src_len)
        # 48kbps -> 384kbps PCM16 = 8x ratio; allocate 12x + 32KB headroom
        dst_cap = max(65536, src_len * 12 + 32768)
        dst_buf = ctypes.create_string_buffer(dst_cap)

        ash = _ACMSTREAMHEADER()
        ash.cbStruct = ctypes.sizeof(_ACMSTREAMHEADER)
        ash.pbSrc = ctypes.cast(src_buf, ctypes.c_void_p).value
        ash.cbSrcLength = src_len
        ash.pbDst = ctypes.cast(dst_buf, ctypes.c_void_p).value
        ash.cbDstLength = dst_cap

        if int(msacm.acmStreamPrepareHeader(has, ctypes.byref(ash), 0)) != 0:
            return b""
        try:
            rc_conv = int(msacm.acmStreamConvert(has, ctypes.byref(ash), 0))
            if rc_conv != 0 or ash.cbDstLengthUsed == 0:
                return b""
            return dst_buf.raw[: int(ash.cbDstLengthUsed)]
        finally:
            msacm.acmStreamUnprepareHeader(has, ctypes.byref(ash), 0)
    finally:
        msacm.acmStreamClose(has, 0)


class _WinMMWaveOutPlayer:
    """Direct hardware PCM player via WinMM waveOutWrite with <10ms cross-thread waveOutReset barge-in."""

    def __init__(self, sample_rate: int = _TTS_PCM_RATE) -> None:
        self.sample_rate = int(sample_rate)
        self._lock = threading.Lock()
        self._hwo: wt.HANDLE | None = None
        self._winmm: Any = None

    def _ensure_open_locked(self) -> tuple[Any, wt.HANDLE] | None:
        if sys.platform != "win32":
            return None
        if self._hwo is not None and self._winmm is not None:
            return self._winmm, self._hwo
        try:
            winmm = ctypes.windll.winmm
            if int(winmm.waveOutGetNumDevs()) <= 0:
                return None
            wfx = _WAVEFORMATEX(
                wFormatTag=_WAVE_FORMAT_PCM,
                nChannels=1,
                nSamplesPerSec=self.sample_rate,
                nAvgBytesPerSec=self.sample_rate * 2,
                nBlockAlign=2,
                wBitsPerSample=16,
                cbSize=0,
            )
            hwo = wt.HANDLE()
            rc = int(winmm.waveOutOpen(ctypes.byref(hwo), _WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0))
            if rc != 0:
                return None
            self._winmm = winmm
            self._hwo = hwo
            return winmm, hwo
        except Exception:
            return None

    def play_pcm_blocking(
        self,
        pcm_bytes: bytes,
        *,
        is_cancelled: Callable[[], bool],
        on_level: Callable[[float], None] | None = None,
    ) -> bool:
        """Stream PCM in 80ms sub-blocks so barge-in & RMS waveform updates happen at ~12.5Hz."""
        if not pcm_bytes or is_cancelled():
            return False
        with self._lock:
            opened = self._ensure_open_locked()
        if opened is None:
            return False
        winmm, hwo = opened

        block_bytes = (self.sample_rate // 12) * 2  # ~83ms chunks
        in_flight: list[tuple[Any, _WAVEHDR]] = []

        def _reap_done() -> None:
            still_active: list[tuple[Any, _WAVEHDR]] = []
            for raw_b, hdr in in_flight:
                if hdr.dwFlags & _WHDR_DONE:
                    with self._lock:
                        if self._hwo is not None:
                            winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                else:
                    still_active.append((raw_b, hdr))
            in_flight[:] = still_active

        try:
            offset = 0
            total = len(pcm_bytes)
            while offset < total and not is_cancelled():
                _reap_done()
                while len(in_flight) >= 4 and not is_cancelled():
                    time.sleep(0.015)
                    _reap_done()
                if is_cancelled():
                    break
                chunk = pcm_bytes[offset : offset + block_bytes]
                offset += len(chunk)
                if callable(on_level):
                    on_level(min(1.0, _pcm_rms_normalized(chunk) * 4.5))
                raw_buf = ctypes.create_string_buffer(chunk, len(chunk))
                hdr = _WAVEHDR(
                    lpData=ctypes.cast(raw_buf, ctypes.c_void_p).value,
                    dwBufferLength=len(chunk),
                )
                with self._lock:
                    if self._hwo is None or is_cancelled():
                        break
                    if int(winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))) != 0:
                        break
                    if int(winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))) != 0:
                        winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                        break
                in_flight.append((raw_buf, hdr))

            while in_flight and not is_cancelled():
                _reap_done()
                if in_flight:
                    time.sleep(0.015)
            return True
        finally:
            if is_cancelled():
                self.reset_now()
            for _raw_b, hdr in in_flight:
                with self._lock:
                    if self._hwo is not None:
                        try:
                            winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                        except Exception:
                            pass
            in_flight.clear()

    def reset_now(self) -> None:
        """Halt hardware audio playback in <10ms from any thread."""
        with self._lock:
            if self._winmm is not None and self._hwo is not None:
                try:
                    self._winmm.waveOutReset(self._hwo)
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            winmm = self._winmm
            hwo = self._hwo
            self._hwo = None
            if winmm is not None and hwo is not None:
                try:
                    winmm.waveOutReset(hwo)
                    winmm.waveOutClose(hwo)
                except Exception:
                    pass


class _WinMMRecorder:
    """Streaming 16kHz 16-bit mono PCM microphone capture via ctypes WinMM waveIn."""

    def __init__(self, *, sample_rate: int = _SAMPLE_RATE, chunk_bytes: int = _CHUNK_BYTES, num_buffers: int = 6) -> None:
        self.sample_rate = int(sample_rate)
        self.chunk_bytes = int(chunk_bytes)
        self.num_buffers = max(2, int(num_buffers))
        self._hwi: wt.HANDLE | None = None
        self._winmm: Any = None
        self._raw_bufs: list[Any] = []
        self._hdrs: list[_WAVEHDR] = []
        self._open = False

    def open(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            winmm = ctypes.windll.winmm
            if int(winmm.waveInGetNumDevs()) <= 0:
                return False
            wfx = _WAVEFORMATEX(
                wFormatTag=_WAVE_FORMAT_PCM,
                nChannels=1,
                nSamplesPerSec=self.sample_rate,
                nAvgBytesPerSec=self.sample_rate * 2,
                nBlockAlign=2,
                wBitsPerSample=16,
                cbSize=0,
            )
            hwi = wt.HANDLE()
            rc = int(winmm.waveInOpen(ctypes.byref(hwi), _WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0))
            if rc != 0:
                return False
            self._winmm = winmm
            self._hwi = hwi
            self._raw_bufs = []
            self._hdrs = []
            for _ in range(self.num_buffers):
                buf = ctypes.create_string_buffer(self.chunk_bytes)
                hdr = _WAVEHDR(
                    lpData=ctypes.cast(buf, ctypes.c_void_p).value,
                    dwBufferLength=self.chunk_bytes,
                )
                winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                self._raw_bufs.append(buf)
                self._hdrs.append(hdr)
            rc_start = int(winmm.waveInStart(hwi))
            if rc_start != 0:
                self.close()
                return False
            self._open = True
            return True
        except Exception as exc:
            logger.debug("WinMM waveIn open failed: %s", exc)
            self.close()
            return False

    def poll_chunks(self) -> list[bytes]:
        """Return any completed PCM chunks and re-queue their buffers immediately."""
        if not self._open or self._hwi is None or self._winmm is None:
            return []
        out: list[bytes] = []
        for idx, hdr in enumerate(self._hdrs):
            if hdr.dwFlags & _WHDR_DONE:
                n = int(hdr.dwBytesRecorded)
                if n > 0:
                    out.append(self._raw_bufs[idx].raw[:n])
                hdr.dwBytesRecorded = 0
                hdr.dwFlags &= ~_WHDR_DONE
                try:
                    self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                except Exception:
                    pass
        return out

    def close(self) -> None:
        winmm = self._winmm
        hwi = self._hwi
        self._open = False
        self._hwi = None
        if winmm is not None and hwi is not None:
            try:
                winmm.waveInStop(hwi)
                winmm.waveInReset(hwi)
                for hdr in self._hdrs:
                    winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(_WAVEHDR))
                winmm.waveInClose(hwi)
            except Exception:
                pass
        self._raw_bufs.clear()
        self._hdrs.clear()


class VoiceEngine:
    """2-stage pipelined neural TTS -> waveOut PCM engine, hybrid hold/tap PTT & adaptive 90s VAD."""

    def __init__(self) -> None:
        self._enabled: bool = False
        self._speaking: bool = False
        self._speech_gen: int = 0
        self._synth_queue: queue.Queue[tuple[int, str, dict[str, Any]] | None] = queue.Queue()
        self._play_queue: queue.Queue[tuple[int, bytes, str, dict[str, Any]] | None] = queue.Queue()
        self._synth_thread: threading.Thread | None = None
        self._play_thread: threading.Thread | None = None
        self._pipeline_lock = threading.Lock()
        self._wave_player = _WinMMWaveOutPlayer(sample_rate=_TTS_PCM_RATE)
        self._sapi_voice: Any = None

        self._recording: bool = False
        self._ptt_recorder: _WinMMRecorder | None = None
        self._ptt_chunks: list[bytes] = []
        self._ptt_rec_thread: threading.Thread | None = None
        self._ptt_rec_stop = threading.Event()
        self._record_path: Path | None = None

        self._ptt_thread: threading.Thread | None = None
        self._ptt_stop = threading.Event()
        self._ptt_tid: int = 0
        self._active_hotkey: str = ""
        self._ptt_callback: Callable[[], None] | None = None
        self._on_barge_in_callback: Callable[[], None] | None = None
        self._on_deadline_nudge: Callable[[str], None] | None = None

        self._live_mode: bool = False
        self._live_stop = threading.Event()
        self._live_thread: threading.Thread | None = None
        self._on_state_change: Callable[[str, float, bool], None] | None = None
        self._stt_backend: str = "auto"  # "auto" | "local" | "cloud"
        self._whisper_model_size: str = "base"

    def set_stt_config(self, *, stt_backend: str = "auto", whisper_model_size: str = "base") -> None:
        mode = str(stt_backend or "auto").strip().lower()
        self._stt_backend = mode if mode in ("auto", "local", "cloud") else "auto"
        self._whisper_model_size = str(whisper_model_size or "base").strip() or "base"

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def is_recording(self) -> bool:
        return self._recording

    @property
    def live_mode(self) -> bool:
        return self._live_mode

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def set_state_callback(self, cb: Callable[[str, float, bool], None] | None) -> None:
        self._on_state_change = cb

    def set_ptt_callback(self, cb: Callable[[], None] | None) -> None:
        self._ptt_callback = cb

    def set_barge_in_callback(self, cb: Callable[[], None] | None) -> None:
        """Register callback invoked on barge-in (e.g. emitting chat.cancel on active voice turns)."""
        self._on_barge_in_callback = cb

    def set_deadline_nudge_callback(self, cb: Callable[[str], None] | None) -> None:
        """Register callback invoked whenever a spoken open-loop deadline nudge is dispatched."""
        self._on_deadline_nudge = cb

    def speak_deadline_nudge(
        self,
        text: str,
        *,
        personality: str = "warm",
        rate_delta: int = -2,
        pitch_delta: int = 0,
    ) -> bool:
        """Sanitize and dispatch a deadline reminder via TTS (if enabled) and any registered nudge callback."""
        clean = sanitize_for_speech(text)
        if not clean:
            return False
        if self._enabled:
            self.speak_async(clean, personality=personality, rate_delta=rate_delta, pitch_delta=pitch_delta)
        if callable(self._on_deadline_nudge):
            self._on_deadline_nudge(clean)
        return bool(self._enabled or callable(self._on_deadline_nudge))

    def _notify_state(self, state: str, level: float = 0.0) -> None:
        if callable(self._on_state_change):
            try:
                self._on_state_change(state, max(0.0, min(1.0, float(level))), self._live_mode)
            except Exception:
                pass

    def _ensure_pipeline_threads(self) -> None:
        with self._pipeline_lock:
            if self._synth_thread is None or not self._synth_thread.is_alive():
                self._synth_thread = threading.Thread(
                    target=self._synth_worker_loop,
                    name="kiri-voice-synth",
                    daemon=True,
                )
                self._synth_thread.start()
            if self._play_thread is None or not self._play_thread.is_alive():
                self._play_thread = threading.Thread(
                    target=self._play_worker_loop,
                    name="kiri-voice-waveout",
                    daemon=True,
                )
                self._play_thread.start()

    @staticmethod
    def _drain_queue(q: queue.Queue[Any]) -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break

    def _synth_worker_loop(self) -> None:
        """Stage 1: Persistent event loop streaming Edge-TTS MP3 chunks in memory & decoding to PCM while Stage 2 plays."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while True:
                item = self._synth_queue.get()
                if item is None:
                    break
                gen, text, style = item
                if not self._enabled or gen != self._speech_gen:
                    continue
                pcm = loop.run_until_complete(self._synthesize_edge_pcm(gen, text, style))
                if gen != self._speech_gen or not self._enabled:
                    continue
                # Push PCM (or b"" to trigger SAPI fallback in playback worker) in strict FIFO order
                self._play_queue.put((gen, pcm, text, style))
        finally:
            loop.close()

    async def _synthesize_edge_pcm(self, gen: int, text: str, style: dict[str, Any]) -> bytes:
        try:
            import edge_tts  # type: ignore[import-not-found]
        except ImportError:
            return b""
        rate_str = f"{style['rate']:+d}%"
        pitch_str = f"{style['pitch']:+d}Hz"
        mp3_chunks: list[bytes] = []
        try:
            comm = edge_tts.Communicate(text, voice=style["edge_voice"], rate=rate_str, pitch=pitch_str)
            async for chunk in comm.stream():
                if gen != self._speech_gen or not self._enabled:
                    return b""
                if chunk.get("type") == "audio":
                    data = chunk.get("data")
                    if isinstance(data, (bytes, bytearray)) and data:
                        mp3_chunks.append(bytes(data))
            if not mp3_chunks or gen != self._speech_gen:
                return b""
            return await asyncio.to_thread(_decode_mp3_to_pcm24k_mono, b"".join(mp3_chunks))
        except Exception as exc:
            logger.debug("In-memory edge-tts stream failed, falling back to SAPI: %s", exc)
            return b""

    def _play_worker_loop(self) -> None:
        """Stage 2: Zero-gap PCM hardware playback over WinMM waveOut (with SAPI fallback)."""
        while True:
            item = self._play_queue.get()
            if item is None:
                break
            gen, pcm, text, style = item
            if not self._enabled or gen != self._speech_gen:
                continue
            self._speaking = True
            self._notify_state("speaking", 0.72)
            try:
                if pcm:
                    last_emit = [0.0]

                    def _on_lvl(lvl: float) -> None:
                        now = time.monotonic()
                        if (now - last_emit[0]) >= 0.12:
                            last_emit[0] = now
                            self._notify_state("speaking", max(0.18, lvl))

                    self._wave_player.play_pcm_blocking(
                        pcm,
                        is_cancelled=lambda g=gen: (not self._enabled or g != self._speech_gen),
                        on_level=_on_lvl,
                    )
                elif gen == self._speech_gen and self._enabled:
                    self._try_sapi_tts(gen, text, style)
            finally:
                if self._play_queue.empty() and self._synth_queue.empty():
                    self._speaking = False
                    self._notify_state("listening" if self._live_mode else "idle", 0.0)

    def _try_sapi_tts(self, gen: int, text: str, style: dict[str, Any]) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            try:
                voice = win32com.client.Dispatch("SAPI.SpVoice")
                self._sapi_voice = voice
                sapi_rate = max(-10, min(10, int(round(style["rate"] / 5.0))))
                sapi_pitch = max(-10, min(10, int(round(style["pitch"] / 2.0))))
                escaped = html.escape(text)
                xml = f'<rate absspeed="{sapi_rate}"><pitch absmiddle="{sapi_pitch}">{escaped}</pitch></rate>'
                voice.Speak(xml, 1 | 2 | 8)
                deadline = time.monotonic() + 90.0
                while gen == self._speech_gen and self._enabled and time.monotonic() < deadline:
                    if int(voice.Status.RunningState) != 2:  # SRSEIsSpeaking
                        break
                    time.sleep(0.03)
                return True
            finally:
                pythoncom.CoUninitialize()
        except Exception as exc:
            logger.debug("SAPI TTS failed: %s", exc)
            return False

    def set_live_mode(
        self,
        enabled: bool,
        *,
        on_utterance: Callable[[str], None] | None = None,
    ) -> bool:
        want = bool(enabled)
        if not want:
            self._live_mode = False
            self._live_stop.set()
            self._live_thread = None
            self._notify_state("idle", 0.0)
            return False

        self._live_mode = True
        self._notify_state("listening", 0.35)
        if callable(on_utterance) and (self._live_thread is None or not self._live_thread.is_alive()):
            self._live_stop.clear()
            self._live_thread = threading.Thread(
                target=self._live_vad_loop,
                args=(on_utterance,),
                name="kiri-voice-vad",
                daemon=True,
            )
            self._live_thread.start()
        return True

    def _live_vad_loop(self, on_utterance: Callable[[str], None]) -> None:
        rec = _WinMMRecorder()
        if not rec.open():
            logger.warning("Live Voice VAD could not open microphone device.")
            self._live_mode = False
            self._notify_state("idle", 0.0)
            return

        preroll: deque[bytes] = deque(maxlen=_VAD_PREROLL_CHUNKS)
        utterance: list[bytes] = []
        in_speech = False
        onset_count = 0
        speech_chunks = 0
        silence_chunks = 0
        noise_floor_ema = 0.007
        last_level_emit = 0.0

        try:
            while not self._live_stop.is_set() and self._live_mode:
                chunks = rec.poll_chunks()
                if not chunks:
                    time.sleep(0.03)
                    continue
                for pcm in chunks:
                    if self._live_stop.is_set() or not self._live_mode:
                        break
                    rms = _pcm_rms_normalized(pcm)
                    now = time.monotonic()
                    if self._speaking:
                        barge_thresh = max(_VAD_BARGE_IN_RMS, noise_floor_ema * 5.0)
                        if rms >= barge_thresh:
                            self.barge_in()
                        else:
                            continue

                    speech_thresh = max(_VAD_MIN_SPEECH_RMS, min(_VAD_MAX_SPEECH_RMS, noise_floor_ema * 3.2))

                    if (now - last_level_emit) >= 0.12:
                        last_level_emit = now
                        self._notify_state("recording" if in_speech else "listening", min(1.0, rms * 8.5))

                    if not in_speech:
                        if rms >= speech_thresh:
                            onset_count += 1
                            if onset_count == 1:
                                utterance.extend(preroll)
                            utterance.append(pcm)
                            if onset_count >= _VAD_ONSET_CHUNKS:
                                in_speech = True
                                speech_chunks = onset_count
                                silence_chunks = 0
                        else:
                            noise_floor_ema = 0.94 * noise_floor_ema + 0.06 * rms
                            onset_count = 0
                            utterance.clear()
                            preroll.append(pcm)
                    else:
                        utterance.append(pcm)
                        if rms >= speech_thresh * 0.85:
                            speech_chunks += 1
                            silence_chunks = 0
                        else:
                            silence_chunks += 1

                        if silence_chunks >= _VAD_SILENCE_CHUNKS or len(utterance) >= _VAD_MAX_CHUNKS:
                            if speech_chunks >= _VAD_MIN_SPEECH_CHUNKS:
                                pcm_all = b"".join(utterance)
                                wav_b64 = base64.b64encode(_encode_wav_bytes(pcm_all)).decode("ascii")
                                try:
                                    on_utterance(wav_b64)
                                except Exception:
                                    logger.debug("Live VAD utterance callback failed", exc_info=True)
                            utterance.clear()
                            preroll.clear()
                            in_speech = False
                            onset_count = 0
                            speech_chunks = 0
                            silence_chunks = 0
        finally:
            rec.close()

    def barge_in(self) -> None:
        """Immediately halt active speech in <10ms and cancel active voice LLM streaming."""
        was_speaking = self._speaking or not self._synth_queue.empty() or not self._play_queue.empty()
        self.stop_speaking()
        self._notify_state("listening" if self._live_mode else "idle", 0.0)
        if was_speaking and callable(self._on_barge_in_callback):
            try:
                self._on_barge_in_callback()
            except Exception:
                pass

    def set_enabled(
        self,
        enabled: bool,
        *,
        hotkey: str = "ctrl+alt+v",
        on_ptt_toggle: Callable[[], None] | None = None,
    ) -> None:
        if callable(on_ptt_toggle):
            self._ptt_callback = on_ptt_toggle
        want = bool(enabled)
        self._enabled = want
        if not want:
            self.set_live_mode(False)
            self.stop_speaking()
            self.unregister_ptt_hotkey()
            self._wave_player.close()
            self._sapi_voice = None
            return
        eff_cb = on_ptt_toggle or self._ptt_callback
        eff_hk = str(hotkey or self._active_hotkey or "ctrl+alt+v").strip()
        if callable(eff_cb) and eff_hk:
            self.register_ptt_hotkey(eff_hk, eff_cb)

    def stop_speaking(self) -> None:
        self._speech_gen += 1
        self._speaking = False
        self._drain_queue(self._synth_queue)
        self._drain_queue(self._play_queue)
        self._wave_player.reset_now()
        if self._sapi_voice is not None:
            try:
                self._sapi_voice.Speak("", 2)  # SVSFPurgeBeforeSpeak
            except Exception:
                pass

    def speak_async(
        self,
        text: str,
        *,
        personality: str = "normal",
        rate_delta: int = 0,
        pitch_delta: int = 0,
    ) -> None:
        """Enqueue a sentence/utterance into the zero-gap pipelined TTS queue without spawning ad-hoc threads."""
        if not self._enabled:
            return
        clean = sanitize_for_speech(text)
        if not clean:
            return
        style = get_voice_style(personality, rate_delta=rate_delta, pitch_delta=pitch_delta)
        self._ensure_pipeline_threads()
        self._synth_queue.put((self._speech_gen, clean, style))

    def start_recording(self) -> bool:
        if sys.platform != "win32" or self._recording:
            return False
        rec = _WinMMRecorder()
        if rec.open():
            self._ptt_recorder = rec
            self._ptt_chunks = []
            self._ptt_rec_stop.clear()
            self._recording = True

            def _drain() -> None:
                last_emit = 0.0
                while not self._ptt_rec_stop.is_set():
                    chunks = rec.poll_chunks()
                    if not chunks:
                        time.sleep(0.03)
                        continue
                    for pcm in chunks:
                        self._ptt_chunks.append(pcm)
                        now = time.monotonic()
                        if (now - last_emit) >= 0.12:
                            last_emit = now
                            self._notify_state("recording", min(1.0, _pcm_rms_normalized(pcm) * 8.5))

            self._ptt_rec_thread = threading.Thread(target=_drain, name="kiri-ptt-rec", daemon=True)
            self._ptt_rec_thread.start()
            return True

        # Fallback to MCI waveaudio if waveIn failed
        self._record_path = Path(tempfile.gettempdir()) / f"kiri_ptt_{os.getpid()}.wav"
        try:
            self._record_path.unlink(missing_ok=True)
        except OSError:
            pass
        _mci_send("close kiri_mic")
        rc1 = _mci_send("open new Type waveaudio Alias kiri_mic")
        rc2 = _mci_send("record kiri_mic")
        if rc1 == 0 and rc2 == 0:
            self._recording = True
            return True
        _mci_send("close kiri_mic")
        return False

    async def stop_and_transcribe(self, brain: Any) -> str:
        if not self._recording:
            return ""
        self._recording = False

        wav_bytes = b""
        if self._ptt_recorder is not None:
            self._ptt_rec_stop.set()
            rec = self._ptt_recorder
            self._ptt_recorder = None
            t = self._ptt_rec_thread
            self._ptt_rec_thread = None
            if t is not None:
                t.join(timeout=1.0)
            self._ptt_chunks.extend(rec.poll_chunks())
            rec.close()
            pcm_all = b"".join(self._ptt_chunks)
            self._ptt_chunks.clear()
            if not pcm_all or _pcm_rms_normalized(pcm_all) < _SILENCE_RMS_FLOOR:
                return ""
            wav_bytes = _encode_wav_bytes(pcm_all)
        else:
            wav_path = self._record_path
            if sys.platform == "win32" and wav_path is not None:
                _mci_send("stop kiri_mic")
                _mci_send(f'save kiri_mic "{wav_path}"')
                _mci_send("close kiri_mic")
            if wav_path is not None and wav_path.is_file():
                try:
                    wav_bytes = await asyncio.to_thread(wav_path.read_bytes)
                finally:
                    try:
                        wav_path.unlink(missing_ok=True)
                    except OSError:
                        pass

        if not wav_bytes:
            return ""
        transcript = ""
        if self._stt_backend in ("auto", "local"):
            local_text = await asyncio.to_thread(
                transcribe_local_whisper,
                wav_bytes,
                model_size=self._whisper_model_size,
            )
            if local_text:
                transcript = local_text
            elif self._stt_backend == "local":
                return ""
        if not transcript and brain is not None and hasattr(brain, "transcribe_audio"):
            wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
            transcript = await brain.transcribe_audio(wav_b64)
        if transcript and (memory := getattr(brain, "memory", None)) is not None:
            try:
                from core.synapses.episodic_voice_synapse import handle_voice_deadline_transcript

                await asyncio.to_thread(
                    handle_voice_deadline_transcript,
                    memory,
                    transcript=transcript,
                    voice_engine=self,
                )
            except Exception:
                logger.debug("Voice deadline transcript synapse failed", exc_info=True)
        return transcript

    def register_ptt_hotkey(self, hotkey: str, callback: Callable[[], None]) -> None:
        if sys.platform != "win32":
            return
        self._ptt_callback = callback
        norm = str(hotkey or "ctrl+alt+v").strip().lower()
        if self._active_hotkey == norm and self._ptt_thread is not None and self._ptt_thread.is_alive():
            return
        self.unregister_ptt_hotkey(keep_callback=True)
        parts = [p.strip() for p in norm.split("+") if p.strip()]
        mods = 0
        vk = ord("V")
        for p in parts:
            if p in ("ctrl", "control"):
                mods |= 0x0002
            elif p == "alt":
                mods |= 0x0001
            elif p == "shift":
                mods |= 0x0004
            elif p == "space":
                vk = 0x20
            elif len(p) == 1 and p.isalnum():
                vk = ord(p.upper())
        self._active_hotkey = norm
        self._ptt_stop.clear()

        def _runner() -> None:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._ptt_tid = int(kernel32.GetCurrentThreadId())
            HOTKEY_ID = 0xDF02
            WM_HOTKEY = 0x0312
            if not user32.RegisterHotKey(None, HOTKEY_ID, mods | _MOD_NOREPEAT, vk):
                if not user32.RegisterHotKey(None, HOTKEY_ID, mods, vk):
                    return
            try:
                msg = wt.MSG()
                while not self._ptt_stop.is_set():
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        was_rec_before = self._recording
                        press_t0 = time.monotonic()
                        try:
                            callback()
                        except Exception:
                            continue
                        # Hybrid Hold-or-Tap PTT: if press started recording and user holds >350ms,
                        # automatically stop & transcribe upon physical key release!
                        if not was_rec_before:
                            threading.Thread(
                                target=self._watch_ptt_hold_release,
                                args=(vk, press_t0, callback),
                                name="kiri-ptt-hold",
                                daemon=True,
                            ).start()
            finally:
                user32.UnregisterHotKey(None, HOTKEY_ID)

        self._ptt_thread = threading.Thread(target=_runner, name="kiri-voice-ptt", daemon=True)
        self._ptt_thread.start()

    def _watch_ptt_hold_release(self, vk: int, press_t0: float, callback: Callable[[], None]) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        time.sleep(0.06)
        while not self._ptt_stop.is_set():
            down = bool(int(user32.GetAsyncKeyState(vk)) & 0x8000)
            if not down:
                held_s = time.monotonic() - press_t0
                if held_s >= _HOLD_PTT_THRESHOLD_S and self._recording:
                    try:
                        callback()
                    except Exception:
                        pass
                return
            time.sleep(0.025)

    def unregister_ptt_hotkey(self, *, keep_callback: bool = True) -> None:
        if not keep_callback:
            self._ptt_callback = None
        self._ptt_stop.set()
        if sys.platform == "win32" and self._ptt_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._ptt_tid, 0x0012, 0, 0)
            except Exception:
                pass
        self._ptt_tid = 0
        self._ptt_thread = None
        self._active_hotkey = ""
