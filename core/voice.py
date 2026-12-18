from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.wintypes as wt
import html
import logging
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Final

logger = logging.getLogger(__name__)

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_MD_SYNTAX_RE = re.compile(r"(?:^|\n)\s{0,3}(?:#{1,6}\s+|[-*+]\s+|\d+\.\s+)|[*_~]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n{2,}")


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

        # Strip/skip complete or open fenced code blocks
        while "```" in self._buf:
            before, after = self._buf.split("```", 1)
            if not self._in_code_fence:
                # Emit prose before opening fence
                self._in_code_fence = True
                if before.strip():
                    out.extend(self._emit_prose(before, flush_all=True))
                self._buf = after
            else:
                # Closing fence found; discard code interior
                self._in_code_fence = False
                self._buf = after

        if self._in_code_fence:
            return out

        parts = _SENTENCE_SPLIT_RE.split(self._buf)
        if len(parts) > 1:
            for sent in parts[:-1]:
                out.extend(self._emit_prose(sent, flush_all=True))
            self._buf = parts[-1]
        return out

    def flush(self) -> list[str]:
        if self._in_code_fence:
            self._buf = ""
            self._in_code_fence = False
            return []
        rem = self._buf
        self._buf = ""
        return self._emit_prose(rem, flush_all=True)

    def _emit_prose(self, text: str, *, flush_all: bool = False) -> list[str]:
        del flush_all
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


class VoiceEngine:
    """Optional persona-matched TTS & WinMM push-to-talk engine (0 extra RAM when disabled)."""

    def __init__(self) -> None:
        self._enabled: bool = False
        self._speak_lock = threading.Lock()
        self._sapi_voice: Any = None
        self._recording: bool = False
        self._record_path: Path | None = None
        self._ptt_thread: threading.Thread | None = None
        self._ptt_stop = threading.Event()
        self._ptt_tid: int = 0
        self._active_hotkey: str = ""
        self._live_mode: bool = False
        self._on_state_change: Callable[[str, float, bool], None] | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def live_mode(self) -> bool:
        return self._live_mode

    def set_state_callback(self, cb: Callable[[str, float, bool], None] | None) -> None:
        self._on_state_change = cb

    def _notify_state(self, state: str, level: float = 0.0) -> None:
        if callable(self._on_state_change):
            try:
                self._on_state_change(state, level, self._live_mode)
            except Exception:
                pass

    def set_live_mode(self, enabled: bool) -> bool:
        self._live_mode = bool(enabled)
        self._notify_state("listening" if self._live_mode else "idle", 0.35 if self._live_mode else 0.0)
        return self._live_mode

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
            self.stop_speaking()
            self.unregister_ptt_hotkey()
            self._sapi_voice = None
            return
        if callable(on_ptt_toggle) and hotkey:
            self.register_ptt_hotkey(hotkey, on_ptt_toggle)

    def stop_speaking(self) -> None:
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
            if not self._enabled:
                return
            self._notify_state("speaking", 0.75)
            try:
                if self._try_edge_tts(text, style):
                    return
                self._try_sapi_tts(text, style)
            finally:
                self._notify_state("listening" if self._live_mode else "idle", 0.0)

    def _try_edge_tts(self, text: str, style: dict[str, Any]) -> bool:
        try:
            import edge_tts  # type: ignore[import-not-found]
        except ImportError:
            return False
        tmp_mp3 = Path(tempfile.gettempdir()) / f"kiri_tts_{os.getpid()}.mp3"
        rate_str = f"{style['rate']:+d}%"
        pitch_str = f"{style['pitch']:+d}Hz"
        try:
            async def _gen() -> None:
                comm = edge_tts.Communicate(text, voice=style["edge_voice"], rate=rate_str, pitch=pitch_str)
                await comm.save(str(tmp_mp3))

            asyncio.run(_gen())
            if sys.platform == "win32" and tmp_mp3.is_file():
                _mci_send("stop kiri_tts")
                _mci_send("close kiri_tts")
                _mci_send(f'open "{tmp_mp3}" type mpegvideo alias kiri_tts')
                _mci_send("play kiri_tts")
            return True
        except Exception as exc:
            logger.debug("edge-tts failed, falling back to SAPI: %s", exc)
            return False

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
                # SVSFlagsAsync (1) | SVSFPurgeBeforeSpeak (2) | SVSFIsXML (8)
                voice.Speak(xml, 1 | 2 | 8)
                return True
            finally:
                pythoncom.CoUninitialize()
        except Exception as exc:
            logger.debug("SAPI TTS failed: %s", exc)
            return False

    def start_recording(self) -> bool:
        if sys.platform != "win32" or self._recording:
            return False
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
        wav_path = self._record_path
        if sys.platform == "win32" and wav_path is not None:
            _mci_send("stop kiri_mic")
            _mci_send(f'save kiri_mic "{wav_path}"')
            _mci_send("close kiri_mic")
        if wav_path is None or not wav_path.is_file():
            return ""
        try:
            raw_bytes = await asyncio.to_thread(wav_path.read_bytes)
            wav_b64 = base64.b64encode(raw_bytes).decode("ascii")
            if brain is not None and hasattr(brain, "transcribe_audio"):
                return await brain.transcribe_audio(wav_b64)
            return ""
        finally:
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass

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
