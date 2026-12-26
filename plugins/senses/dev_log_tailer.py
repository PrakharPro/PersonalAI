from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import time
from typing import Any, Final

from core.bus import Event, Priority
from core.loader import PluginContext, sense

_BLOCKED_NAMES: Final[frozenset[str]] = frozenset({"credentials.json", "secrets.json", "id_rsa", "id_ed25519"})
_BLOCKED_SUFFIXES: Final[tuple[str, ...]] = (".pem", ".key", ".pfx", ".p12", ".secret", ".secrets")
_LOG_SUBDIRS: Final[tuple[str, ...]] = ("logs", "log", "data/logs", ".next", "tmp")
_LOG_SUFFIXES: Final[tuple[str, ...]] = (".log", ".out", ".err")
_LOG_PREFIXES: Final[tuple[str, ...]] = ("npm-debug.log", "yarn-error.log")

_PY_TB_HEADER: Final[str] = "Traceback (most recent call last):"
_PY_FRAME_RE: Final[re.Pattern[str]] = re.compile(r'^\s+File "([^"]+)", line (\d+), in (.+)$')
_PY_EXC_RE: Final[re.Pattern[str]] = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt|Fault))(?::\s*(.*))?$"
)
_JS_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:Uncaught\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)):\s*(.+)$"
)
_JS_FRAME_RE: Final[re.Pattern[str]] = re.compile(r"^\s+at\s+(.+)$")

_HEX_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]+")
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS_RE: Final[re.Pattern[str]] = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")

_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
    (
        re.compile(
            r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{12,}|nvapi-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}"
            r"|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"(https?|postgres(?:ql)?|mysql|redis|amqp|mongodb(?:\+srv)?)://([^/\s:@]+):([^/\s@]+)@"), r"\1://[REDACTED]@"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|pwd|private[_-]?key|access[_-]?key|client[_-]?secret)"
            r"\s*([:=])\s*(['\"]?)([^\s'\",;}{)\]]+)\3"
        ),
        r"\1\2[REDACTED]",
    ),
)

MAX_PENDING_LINES: Final[int] = 40
MAX_SEEN_FINGERPRINTS: Final[int] = 256


def is_blocked_secret_path(path: Path | str) -> bool:
    """Return True for .env* and secret/credential/key files that must never be read."""
    name = Path(path).name.lower()
    return name.startswith(".env") or name in _BLOCKED_NAMES or name.endswith(_BLOCKED_SUFFIXES)


def redact_secrets(text: str) -> tuple[str, bool]:
    """Replace credentials, tokens, private keys, JWTs, and secret assignments with [REDACTED]."""
    out, changed = str(text or ""), False
    for pattern, repl in _SECRET_PATTERNS:
        out, count = pattern.subn(repl, out)
        changed = changed or bool(count)
    return out, changed


@dataclass(slots=True)
class _TailCursor:
    inode: int = 0
    offset: int = 0
    pending: str = ""


@dataclass(frozen=True, slots=True)
class CrashSummary:
    fingerprint: str
    runtime: str
    exception_type: str
    message: str
    top_frame: str
    frames: tuple[str, ...]
    log_path: str
    occurrences: int
    snippet: str
    redacted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint, "runtime": self.runtime, "exception_type": self.exception_type,
            "message": self.message, "top_frame": self.top_frame, "frames": list(self.frames),
            "log_path": self.log_path, "occurrences": self.occurrences, "snippet": self.snippet, "redacted": self.redacted,
        }


def _normalize_for_fp(text: str) -> str:
    norm = _HEX_ADDR_RE.sub("0xADDR", _UUID_RE.sub("<UUID>", _ISO_TS_RE.sub("<TS>", text)))
    return " ".join(norm.split()).strip()[:200]


def _build_crash(*, runtime: str, exc_type: str, message: str, frames: Sequence[str], raw_snippet: str, source_path: str) -> dict[str, Any]:
    clean_msg, c1 = redact_secrets(message.strip())
    frame_results = [redact_secrets(f.strip()) for f in frames[:12]]
    clean_frames = tuple(txt for txt, _ in frame_results)
    c2 = any(ch for _, ch in frame_results)
    clean_snippet, c3 = redact_secrets(raw_snippet.strip())
    top_frame = clean_frames[-1] if runtime == "python" and clean_frames else (clean_frames[0] if clean_frames else "")
    fp_src = "|".join((runtime, exc_type, _normalize_for_fp(top_frame), _normalize_for_fp(clean_msg)))
    fp = hashlib.sha256(fp_src.encode("utf-8", errors="replace")).hexdigest()[:16]
    return CrashSummary(
        fingerprint=fp, runtime=runtime, exception_type=exc_type, message=clean_msg[:300],
        top_frame=top_frame[:240], frames=clean_frames, log_path=source_path,
        occurrences=1, snippet=clean_snippet[:1200], redacted=bool(c1 or c2 or c3),
    ).to_dict()


def extract_tracebacks(text: str, *, source_path: str = "") -> tuple[list[dict[str, Any]], str]:
    """Parse Python and Node/JS/TS tracebacks, returning (summaries, pending_tail)."""
    if not text:
        return [], ""
    lines = text.splitlines()
    crashes: list[dict[str, Any]] = []
    pending_lines: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip().startswith(_PY_TB_HEADER):
            start, j, frames, exc_match = i, i + 1, [], None
            while j < n:
                ln = lines[j]
                fm = _PY_FRAME_RE.match(ln)
                if fm:
                    frames.append(f"{fm.group(1)}:{fm.group(2)} in {fm.group(3).strip()}")
                    j += 1
                elif ln.startswith((" ", "\t")) or not ln.strip():
                    j += 1
                else:
                    exc_match = _PY_EXC_RE.match(ln.strip())
                    break
            if exc_match is not None:
                crashes.append(_build_crash(
                    runtime="python", exc_type=exc_match.group(1), message=exc_match.group(2) or "",
                    frames=frames, raw_snippet="\n".join(lines[start : j + 1]), source_path=source_path,
                ))
                i = j + 1
            elif j >= n:
                pending_lines = lines[start:][-MAX_PENDING_LINES:]
                break
            else:
                i = j
            continue
        jm = _JS_ERR_RE.match(lines[i].strip())
        if jm and (i + 1) < n and _JS_FRAME_RE.match(lines[i + 1]):
            start, j, frames = i, i + 1, []
            while j < n and (fm := _JS_FRAME_RE.match(lines[j])):
                frames.append(fm.group(1).strip())
                j += 1
            crashes.append(_build_crash(
                runtime="node", exc_type=jm.group(1), message=jm.group(2),
                frames=frames, raw_snippet="\n".join(lines[start:j]), source_path=source_path,
            ))
            i = j
            continue
        i += 1
    return crashes, "\n".join(pending_lines)


def _is_candidate_log_file(path: Path) -> bool:
    low = path.name.lower()
    return not is_blocked_secret_path(path) and (low.endswith(_LOG_SUFFIXES) or low.startswith(_LOG_PREFIXES))


def discover_log_files(workspaces: Sequence[Path | str], *, max_files: int = 32) -> list[Path]:
    """Non-recursively discover dev/build log files inside workspace roots and safe log dirs."""
    found: list[Path] = []
    seen: set[str] = set()
    for ws in workspaces:
        root = Path(ws)
        if not root.is_dir():
            continue
        for d in [root, *(root / sub for sub in _LOG_SUBDIRS)]:
            if not d.is_dir():
                continue
            try:
                entries = list(d.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file() or not _is_candidate_log_file(entry):
                    continue
                key = str(entry.resolve(strict=False)).lower()
                if key not in seen:
                    seen.add(key)
                    found.append(entry)
                    if len(found) >= max_files:
                        return found
    return found


@sense("dev_log_tailer", description="Secret-redacted incremental dev/build log traceback tailer")
class DevLogTracebackTailerSense:
    """Incrementally tails dev/build logs, redacts secrets, and deduplicates tracebacks."""

    def __init__(
        self,
        *,
        log_paths: Sequence[Path | str] | None = None,
        dedupe_window_s: float = 300.0,
        max_bytes_per_read: int = 262_144,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._log_paths: list[Path] = [Path(p) for p in log_paths] if log_paths else []
        self._dedupe_window_s = max(0.0, float(dedupe_window_s))
        self._max_bytes_per_read = max(1024, int(max_bytes_per_read))
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._cursors: dict[str, _TailCursor] = {}
        self._seen: dict[str, tuple[float, int]] = {}

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config or {}
        if "dedupe_window_s" in cfg:
            self._dedupe_window_s = max(0.0, float(cfg["dedupe_window_s"]))
        if isinstance(cfg.get("log_paths"), Sequence):
            self._log_paths = [Path(p) for p in cfg["log_paths"] if str(p).strip()]

    async def stop(self) -> None:
        self._ctx = None

    def tail_file(self, path: Path | str) -> tuple[str, int, bool]:
        """Read only newly appended bytes since the last offset. Returns (text, bytes_read, blocked)."""
        p = Path(path)
        if is_blocked_secret_path(p):
            return "", 0, True
        try:
            st = p.stat()
        except OSError:
            return "", 0, False
        key = str(p.resolve(strict=False)).lower()
        cursor = self._cursors.setdefault(key, _TailCursor(inode=int(st.st_ino), offset=0))
        if st.st_ino == cursor.inode and st.st_size == cursor.offset:
            return "", 0, False
        if st.st_ino != cursor.inode or st.st_size < cursor.offset:
            cursor.inode, cursor.offset, cursor.pending = int(st.st_ino), 0, ""
        start = max(cursor.offset, st.st_size - self._max_bytes_per_read)
        try:
            with p.open("rb") as fh:
                fh.seek(start)
                data = fh.read(self._max_bytes_per_read)
                cursor.offset = fh.tell()
        except OSError:
            return "", 0, False
        return data.decode("utf-8", errors="replace"), len(data), False

    def scan_once(
        self,
        *,
        log_paths: Sequence[Path | str] | None = None,
        workspaces: Sequence[Path | str] | None = None,
    ) -> dict[str, Any]:
        """Scan configured/discovered log files once, redacting secrets and deduplicating crashes."""
        targets: list[Path] = []
        seen_keys: set[str] = set()
        candidates = list(log_paths if log_paths is not None else self._log_paths)
        if workspaces:
            candidates.extend(discover_log_files(workspaces))
        for raw in candidates:
            p = Path(raw)
            key = str(p.resolve(strict=False)).lower()
            if key not in seen_keys:
                seen_keys.add(key)
                targets.append(p)

        bytes_read = total_extracted = suppressed = skipped_secret = 0
        emitted: list[dict[str, Any]] = []
        now = self._clock()
        for p in targets:
            chunk, nbytes, blocked = self.tail_file(p)
            if blocked:
                skipped_secret += 1
                continue
            bytes_read += nbytes
            if not chunk:
                continue
            cursor = self._cursors.get(str(p.resolve(strict=False)).lower())
            combined = f"{cursor.pending}\n{chunk}" if (cursor and cursor.pending) else chunk
            crashes, pending = extract_tracebacks(combined, source_path=str(p))
            if cursor is not None:
                cursor.pending = pending
            total_extracted += len(crashes)
            for crash in crashes:
                fp = crash["fingerprint"]
                prev = self._seen.get(fp)
                if prev is not None:
                    last_ts, new_count = prev[0], prev[1] + 1
                    if (now - last_ts) < self._dedupe_window_s:
                        self._seen[fp] = (last_ts, new_count)
                        suppressed += 1
                        continue
                    crash["occurrences"] = new_count
                    self._seen[fp] = (now, new_count)
                else:
                    if len(self._seen) >= MAX_SEEN_FINGERPRINTS:
                        self._seen.pop(min(self._seen, key=lambda k: self._seen[k][0]), None)
                    self._seen[fp] = (now, 1)
                emitted.append(crash)
                if self._ctx is not None:
                    self._ctx.bus.emit_nowait(Event(
                        topic="sense.dev_log.traceback", payload=crash, source="dev_log_tailer", priority=Priority.HIGH
                    ))
        return {
            "ok": True, "files_scanned": len(targets) - skipped_secret, "bytes_read": bytes_read,
            "crashes": emitted, "total_extracted": total_extracted,
            "suppressed_duplicates": suppressed, "skipped_secret_files": skipped_secret,
        }
