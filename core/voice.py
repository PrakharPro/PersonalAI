from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.wintypes as wt
import html
import io
import logging
import math
import os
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

# Per-personality voice style profiles (Edge-TTS neural voice + SAPI XML rate/pitch offsets)
PERSONALITY_VOICE_STYLES: Final[dict[str, dict[str, Any]]] = {
    "normal": {"edge_voice": "en-US-AriaNeural", "rate": 0, "pitch": 0},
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
_CHUNK_FRAMES = 1600  # 100ms at 16kHz
_CHUNK_BYTES = _CHUNK_FRAMES * 2  # 16-bit mono
_SILENCE_RMS_FLOOR = 0.008
_VAD_SPEECH_RMS = 0.025
_VAD_BARGE_IN_RMS = 0.08
_VAD_ONSET_CHUNKS = 2
_VAD_SILENCE_CHUNKS = 11  # ~1.1s trailing silence
_VAD_MAX_CHUNKS = 150  # 15s max utterance
_VAD_MIN_SPEECH_CHUNKS = 4  # ~0.4s minimum speech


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
    base = PERSONALITY_VOICE_STYLES.get(str(personality or "normal").strip().lower(), PERSONALITY_VOICE_STYLES["normal"])
    return {
        "edge_voice": str(base["edge_voice"]),
        "rate": max(-50, min(50, int(base["rate"]) + int(rate_delta))),
        "pitch": max(-20, min(20, int(base["pitch"]) + int(pitch_delta))),
    }


def _mci_send(cmd: str) -> int:
    if sys.platform != "win32":
        return -1
    return int(ctypes.windll.winmm.mciSendStringW(cmd, None, 0, None))


def _mci_query(cmd: str) -> str:
    if sys.platform != "win32":
        return ""
    buf = ctypes.create_unicode_buffer(128)
    rc = int(ctypes.windll.winmm.mciSendStringW(cmd, buf, len(buf), None))
    return buf.value.strip().lower() if rc == 0 else ""


# Pure-stdlib WinMM waveIn PCM recorder structs
class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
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
_WAVE_MAPPER = 0xFFFFFFFF


class _WinMMRecorder:
    """Streaming 16kHz 16-bit mono PCM microphone capture via ctypes WinMM waveIn."""

    def __init__(self, *, sample_rate: int = _SAMPLE_RATE, chunk_bytes: int = _CHUNK_BYTES, num_buffers: int = 4) -> None:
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
    """Optional persona-matched neural TTS, WinMM PTT capture & hands-free VAD (0 extra RAM when disabled)."""

    def __init__(self) -> None:
        self._enabled: bool = False
        self._speak_lock = threading.Lock()
        self._speak_cancel = threading.Event()
        self._speaking: bool = False
        self._tts_seq: int = 0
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
        self._live_mode: bool = False
        self._live_stop = threading.Event()
        self._live_thread: threading.Thread | None = None
        self._on_state_change: Callable[[str, float, bool], None] | None = None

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

    def _notify_state(self, state: str, level: float = 0.0) -> None:
        if callable(self._on_state_change):
            try:
                self._on_state_change(state, max(0.0, min(1.0, float(level))), self._live_mode)
            except Exception:
                pass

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

        utterance: list[bytes] = []
        in_speech = False
        onset_count = 0
        speech_chunks = 0
        silence_chunks = 0
        last_level_emit = 0.0

        try:
            while not self._live_stop.is_set() and self._live_mode:
                chunks = rec.poll_chunks()
                if not chunks:
                    time.sleep(0.04)
                    continue
                for pcm in chunks:
                    if self._live_stop.is_set() or not self._live_mode:
                        break
                    rms = _pcm_rms_normalized(pcm)
                    now = time.monotonic()
                    if self._speaking:
                        # Avoid speaker echo loop; only louder voice triggers barge-in
                        if rms >= _VAD_BARGE_IN_RMS:
                            self.barge_in()
                        else:
                            continue

                    if (now - last_level_emit) >= 0.18:
                        last_level_emit = now
                        self._notify_state("recording" if in_speech else "listening", min(1.0, rms * 8.0))

                    if not in_speech:
                        if rms >= _VAD_SPEECH_RMS:
                            onset_count += 1
                            utterance.append(pcm)
                            if onset_count >= _VAD_ONSET_CHUNKS:
                                in_speech = True
                                speech_chunks = onset_count
                                silence_chunks = 0
                        else:
                            onset_count = 0
                            utterance.clear()
                    else:
                        utterance.append(pcm)
                        if rms >= _VAD_SPEECH_RMS:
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
                            in_speech = False
                            onset_count = 0
                            speech_chunks = 0
                            silence_chunks = 0
        finally:
            rec.close()

    def barge_in(self) -> None:
        """Immediately stop any active speech playback so the user can interrupt Kiri."""
        self.stop_speaking()
        self._notify_state("listening" if self._live_mode else "idle", 0.0)

    def set_enabled(
        self,
        enabled: bool,
        *,
        hotkey: str = "ctrl+alt+v",
        on_ptt_toggle: Callable[[], None] | None = None,
    ) -> None:
        want = bool(enabled)
        self._enabled = want
        if not want:
            self.set_live_mode(False)
            self.stop_speaking()
            self.unregister_ptt_hotkey()
            self._sapi_voice = None
            return
        if callable(on_ptt_toggle) and hotkey:
            self.register_ptt_hotkey(hotkey, on_ptt_toggle)

    def stop_speaking(self) -> None:
        self._speak_cancel.set()
        self._speaking = False
        if sys.platform == "win32":
            try:
                _mci_send("stop kiri_tts")
                _mci_send("close kiri_tts")
            except Exception:
                pass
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
        """Speak text non-blockingly in a daemon thread when enabled; no-op when disabled."""
        if not self._enabled:
            return
        clean = sanitize_for_speech(text)
        if not clean:
            return
        self._speak_cancel.clear()
        style = get_voice_style(personality, rate_delta=rate_delta, pitch_delta=pitch_delta)
        t = threading.Thread(
            target=self._speak_sync,
            args=(clean, style),
            name="kiri-voice-tts",
            daemon=True,
        )
        t.start()

    def _speak_sync(self, text: str, style: dict[str, Any]) -> None:
        with self._speak_lock:
            if not self._enabled or self._speak_cancel.is_set():
                return
            self._speaking = True
            self._notify_state("speaking", 0.75)
            try:
                if self._try_edge_tts(text, style):
                    return
                if not self._speak_cancel.is_set():
                    self._try_sapi_tts(text, style)
            finally:
                self._speaking = False
                self._notify_state("listening" if self._live_mode else "idle", 0.0)

    def _try_edge_tts(self, text: str, style: dict[str, Any]) -> bool:
        try:
            import edge_tts  # type: ignore[import-not-found]
        except ImportError:
            return False
        self._tts_seq += 1
        tmp_mp3 = Path(tempfile.gettempdir()) / f"kiri_tts_{os.getpid()}_{self._tts_seq}.mp3"
        rate_str = f"{style['rate']:+d}%"
        pitch_str = f"{style['pitch']:+d}Hz"
        try:
            async def _gen() -> None:
                comm = edge_tts.Communicate(text, voice=style["edge_voice"], rate=rate_str, pitch=pitch_str)
                await comm.save(str(tmp_mp3))

            asyncio.run(_gen())
            if self._speak_cancel.is_set() or not self._enabled:
                return True
            if sys.platform == "win32" and tmp_mp3.is_file():
                _mci_send("stop kiri_tts")
                _mci_send("close kiri_tts")
                rc_open = _mci_send(f'open "{tmp_mp3}" type mpegvideo alias kiri_tts')
                if rc_open != 0:
                    return False
                _mci_send("play kiri_tts")
                deadline = time.monotonic() + 60.0
                while not self._speak_cancel.is_set() and self._enabled and time.monotonic() < deadline:
                    mode = _mci_query("status kiri_tts mode")
                    if mode in ("stopped", ""):
                        break
                    time.sleep(0.05)
                _mci_send("stop kiri_tts")
                _mci_send("close kiri_tts")
            return True
        except Exception as exc:
            logger.debug("edge-tts failed, falling back to SAPI: %s", exc)
            return False
        finally:
            try:
                tmp_mp3.unlink(missing_ok=True)
            except OSError:
                pass

    def _try_sapi_tts(self, text: str, style: dict[str, Any]) -> bool:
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
                deadline = time.monotonic() + 60.0
                while not self._speak_cancel.is_set() and self._enabled and time.monotonic() < deadline:
                    if int(voice.Status.RunningState) != 2:  # SRSEIsSpeaking
                        break
                    time.sleep(0.05)
                return True
            finally:
                pythoncom.CoUninitialize()
        except Exception as exc:
            logger.debug("SAPI TTS failed: %s", exc)
            return False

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
                        time.sleep(0.04)
                        continue
                    for pcm in chunks:
                        self._ptt_chunks.append(pcm)
                        now = time.monotonic()
                        if (now - last_emit) >= 0.15:
                            last_emit = now
                            self._notify_state("recording", min(1.0, _pcm_rms_normalized(pcm) * 8.0))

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
        wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
        if brain is not None and hasattr(brain, "transcribe_audio"):
            return await brain.transcribe_audio(wav_b64)
        return ""

    def register_ptt_hotkey(self, hotkey: str, callback: Callable[[], None]) -> None:
        if sys.platform != "win32":
            return
        norm = str(hotkey or "ctrl+alt+v").strip().lower()
        if self._active_hotkey == norm and self._ptt_thread is not None and self._ptt_thread.is_alive():
            return
        self.unregister_ptt_hotkey()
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
            if not user32.RegisterHotKey(None, HOTKEY_ID, mods, vk):
                return
            try:
                msg = wt.MSG()
                while not self._ptt_stop.is_set():
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        try:
                            callback()
                        except Exception:
                            pass
            finally:
                user32.UnregisterHotKey(None, HOTKEY_ID)

        self._ptt_thread = threading.Thread(target=_runner, name="kiri-voice-ptt", daemon=True)
        self._ptt_thread.start()

    def unregister_ptt_hotkey(self) -> None:
        self._ptt_stop.set()
        if sys.platform == "win32" and self._ptt_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._ptt_tid, 0x0012, 0, 0)
            except Exception:
                pass
        self._ptt_tid = 0
        self._ptt_thread = None
        self._active_hotkey = ""
