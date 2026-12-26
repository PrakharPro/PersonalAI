from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import re
import sys
import threading
import time
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from core.bus import Event, Priority
from core.loader import PluginContext, sense

MAX_SNIPPET_CHARS: Final[int] = 16_000
MAX_PREVIEW_CHARS: Final[int] = 360
MAX_SEEN_FINGERPRINTS: Final[int] = 128

_PASSWORD_MANAGER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:1password|bitwarden|keepassxc|keepass|lastpass|dashlane|enpass|nordpass|"
    r"proton\s*pass|roboform|keeper\s*(?:vault|security|password)?|passbolt|vaultwarden|"
    r"keychain\s*access|credential\s*manager|windows\s*security|apple\s*passwords)\b"
)
_PRIVATE_BROWSING_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:inprivate|incognito|private\s+browsing|private\s+window|tor\s+browser|guest\s+window)\b"
)
_SECRET_RULES: Final[tuple[tuple[str, re.Pattern[str], str], ...]] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED_JWT]"),
    ("bearer_token", re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED_TOKEN]"),
    ("api_key", re.compile(
        r"\b(?:sk-(?:proj-|ant-|live-|test-|or-v1-)?[A-Za-z0-9_-]{12,}|nvapi-[A-Za-z0-9_-]{12,}"
        r"|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{20,}"
        r"|(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{16,}|gsk_[A-Za-z0-9]{16,})"
    ), "[REDACTED_API_KEY]"),
    ("url_credentials", re.compile(r"(https?|postgres(?:ql)?|mysql|redis|amqp|mongodb(?:\+srv)?)://([^/\s:@]+):([^/\s@]+)@"), r"\1://[REDACTED_CREDENTIALS]@"),
    ("env_secret", re.compile(
        r"(?im)^(\s*(?:export\s+)?[A-Z][A-Z0-9_]*(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PWD|"
        r"PRIVATE_?KEY|ACCESS_?KEY|CLIENT_?SECRET|AUTH_?KEY|WEBHOOK_?SECRET|DATABASE_URL|"
        r"CONNECTION_?STRING|CONN_?STR|CREDENTIAL)[A-Z0-9_]*\s*=\s*)([^\r\n]+)"
    ), r"\1[REDACTED_ENV_SECRET]"),
    ("kv_secret", re.compile(
        r"(?i)(['\"]?(?:api[_-]?key|apikey|client[_-]?secret|access[_-]?token|refresh[_-]?token|"
        r"auth[_-]?token|id[_-]?token|secret[_-]?key|private[_-]?key|access[_-]?key|"
        r"authorization|password|passwd|pwd|secret|token)['\"]?\s*[:=]\s*)"
        r"(['\"]?)([^\s'\",;}{)\]]+)\2"
    ), r"\1\2[REDACTED_SECRET]\2"),
)
_SENSITIVE_QUERY_KEYS: Final[frozenset[str]] = frozenset({
    "api_key", "apikey", "key", "token", "secret", "password", "passwd", "pwd",
    "auth", "access_token", "refresh_token", "sig", "signature", "session", "jwt",
})
_DOC_DOMAIN_HINTS: Final[tuple[str, ...]] = (
    "docs.", "readthedocs.", "developer.", "github.com", "gitlab.com", "stackoverflow.com",
    "fastapi.tiangolo.com", "pydantic.dev", "pypi.org", "npmjs.com", "mdn", "mozilla.org",
    "python.org", "sqlite.org", "postgresql.org", "openai.com", "anthropic.com",
    "microsoft.com", "google.dev", "react.dev", "typescriptlang.org", "nodejs.org",
)
_PY_TB_RE: Final[re.Pattern[str]] = re.compile(r"(?:Traceback \(most recent call last\):|\bFile \"[^\"]+\", line \d+, in \S+)")
_PY_EXC_RE: Final[re.Pattern[str]] = re.compile(r"(?m)^\s*([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Fault))(?::\s*(.*))?$")
_NODE_TB_RE: Final[re.Pattern[str]] = re.compile(r"(?m)(?:Uncaught\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)):\s*(.+)\r?\n\s+at\s+\S+")
_OTHER_TB_RE: Final[re.Pattern[str]] = re.compile(r"(?m)(?:Exception in thread \".+?\"|goroutine \d+ \[|panicked at |\bat\s+[\w.$]+\([\w./\\-]+:\d+(?::\d+)?\))")
_SQL_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("sqlite", re.compile(r"(?i)(?:sqlite3?\.(?:Operational|Integrity|Programming|Database)Error|SQLITE_[A-Z_]+|no such (?:table|column):|(?:UNIQUE|FOREIGN KEY|NOT NULL|CHECK) constraint failed:)")),
    ("postgres", re.compile(r"(?i)(?:psycopg2?\.|SQLSTATE\[[0-9A-Z]{5}\]|ERROR:\s+syntax error at or near|relation \"[^\"]+\" does not exist|column \"[^\"]+\" of relation)")),
    ("mysql", re.compile(r"(?i)(?:You have an error in your SQL syntax|ER_[A-Z_]+:|Unknown column '[^']+' in)")),
    ("oracle", re.compile(r"\bORA-\d{5}\b")),
    ("sql", re.compile(r"(?i)(?:OperationalError|IntegrityError|ProgrammingError|DataError):.*(?:\bSQL\b|\bSELECT\b|\bINSERT\b|\bUPDATE\b|\bDELETE\b|\btable\b|\bcolumn\b|\bconstraint\b|\bsyntax\b)")),
)
_CLASSIFIABLE_CATEGORIES: Final[frozenset[str]] = frozenset({"traceback", "sql_error", "json_blob", "doc_url"})


def is_sensitive_window(window_title: str = "", app_name: str = "") -> tuple[bool, str]:
    """Return (True, reason) for password managers or private/incognito browsing windows."""
    combined = f"{app_name or ''} {window_title or ''}".strip()
    if not combined:
        return False, ""
    if _PASSWORD_MANAGER_RE.search(combined):
        return True, "password_manager"
    if _PRIVATE_BROWSING_RE.search(combined):
        return True, "private_browsing"
    return False, ""


def redact_clipboard_secrets(text: str) -> tuple[str, list[str]]:
    """Strip private keys, JWTs, Bearer/Basic tokens, API keys, URL creds, and .env/KV secrets."""
    out, kinds = str(text or ""), []
    for kind, pattern, repl in _SECRET_RULES:
        out, count = pattern.subn(repl, out)
        if count and kind not in kinds:
            kinds.append(kind)
    return out, kinds


def _sanitize_url(raw_url: str) -> tuple[str, bool]:
    parsed = urlparse(raw_url)
    netloc, query, changed = parsed.netloc, parsed.query, False
    if "@" in netloc:
        netloc, changed = "[REDACTED_CREDENTIALS]@" + netloc.rsplit("@", 1)[-1], True
    if query:
        new_pairs = []
        for k, v in parse_qsl(query, keep_blank_values=True):
            if k.strip().lower() in _SENSITIVE_QUERY_KEYS and v:
                new_pairs.append((k, "[REDACTED_SECRET]"))
                changed = True
            else:
                new_pairs.append((k, v))
        if changed:
            query = urlencode(new_pairs, doseq=True)
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, "")), changed


def _skipped(reason: str, *, category: str = "ignored") -> dict[str, Any]:
    return {"ok": True, "skipped": True, "skip_reason": reason, "category": category, "confidence": 0.0,
            "redacted": False, "redaction_kinds": [], "summary": "", "snippet": "", "metadata": {}, "fingerprint": ""}


def _first_matching_line(text: str, pattern: re.Pattern[str]) -> str:
    lines = [" ".join(ln.split()) for ln in text.splitlines() if ln.strip()]
    for ln in lines:
        if pattern.search(ln):
            return ln[:200]
    return lines[-1][:200] if lines else ""


def _build_signal(category: str, confidence: float, summary: str, snippet: str, redaction_kinds: list[str], metadata: dict[str, Any]) -> dict[str, Any]:
    fp = hashlib.sha256(f"{category}|{summary}".encode("utf-8", errors="replace")).hexdigest()[:16]
    return {"ok": True, "skipped": False, "skip_reason": "", "category": category, "confidence": round(float(confidence), 3),
            "redacted": bool(redaction_kinds), "redaction_kinds": list(redaction_kinds), "summary": summary[:220],
            "snippet": snippet[:MAX_PREVIEW_CHARS], "metadata": metadata, "fingerprint": fp}


def classify_clipboard_snippet(text: str, *, window_title: str = "", app_name: str = "") -> dict[str, Any]:
    """Check window privacy, redact secrets, then classify clipboard text into a safe signal."""
    sensitive, reason = is_sensitive_window(window_title, app_name)
    if sensitive:
        return _skipped(reason)
    raw = str(text or "").strip()
    if not raw:
        return _skipped("empty")
    clean, r_kinds = redact_clipboard_secrets(raw[:MAX_SNIPPET_CHARS])

    for engine, pat in _SQL_PATTERNS:
        if pat.search(clean):
            hl = _first_matching_line(clean, pat)
            return _build_signal("sql_error", 0.89, f"{engine.upper()} error: {hl}"[:200], clean, r_kinds, {"engine": engine, "headline": hl})
    if _PY_TB_RE.search(clean):
        matches = list(_PY_EXC_RE.finditer(clean))
        exc_type = matches[-1].group(1) if matches else "Exception"
        hl = _first_matching_line(clean, _PY_EXC_RE) or f"Python {exc_type}"
        return _build_signal("traceback", 0.92, f"Python traceback: {hl}"[:200], clean, r_kinds, {"runtime": "python", "exception_type": exc_type, "headline": hl})
    if (nm := _NODE_TB_RE.search(clean)):
        hl = f"{nm.group(1)}: {' '.join(nm.group(2).split())}"[:200]
        return _build_signal("traceback", 0.92, f"Node traceback: {hl}"[:200], clean, r_kinds, {"runtime": "node", "exception_type": nm.group(1), "headline": hl})
    if _OTHER_TB_RE.search(clean):
        hl = _first_matching_line(clean, _OTHER_TB_RE)
        return _build_signal("traceback", 0.90, f"Stack trace: {hl}"[:200], clean, r_kinds, {"runtime": "other", "exception_type": "StackTrace", "headline": hl})
    if not any(ch.isspace() for ch in clean) and clean.lower().startswith(("http://", "https://")):
        parsed = urlparse(clean)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            safe_url, u_red = _sanitize_url(clean)
            if u_red and "url_query_secret" not in r_kinds:
                r_kinds.append("url_query_secret")
            dom = parsed.netloc.rsplit("@", 1)[-1].lower()
            is_doc = any(h in dom for h in _DOC_DOMAIN_HINTS)
            return _build_signal("doc_url", 0.86 if is_doc else 0.78, f"URL: {safe_url}"[:200], safe_url, r_kinds,
                                 {"url": safe_url, "domain": dom, "path": parsed.path, "is_doc_domain": is_doc})
    if clean[0] in "{[" and clean[-1] in "}]":
        try:
            obj = json.loads(clean)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and obj:
            keys = [str(k)[:40] for k in list(obj.keys())[:6]]
            return _build_signal("json_blob", 0.84, f"JSON object ({len(obj)} keys: {', '.join(keys)})", clean, r_kinds,
                                 {"root_type": "object", "count": len(obj), "top_keys": keys})
        if isinstance(obj, list) and obj:
            return _build_signal("json_blob", 0.84, f"JSON array ({len(obj)} items)", clean, r_kinds,
                                 {"root_type": "array", "count": len(obj), "top_keys": []})
    return _skipped("unclassified", category="unclassified")


def read_os_clipboard() -> str | None:
    """Safely read Unicode text from the Windows clipboard on demand (never polls)."""
    if sys.platform != "win32":
        return None
    try:
        import win32clipboard  # type: ignore[import-untyped]
        import win32con  # type: ignore[import-untyped]
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                data = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                return str(data) if data is not None else None
            return None
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        return None


@sense("semantic_clipboard", description="Secret-redacted semantic clipboard classifier sense")
class SemanticClipboardSense:
    """Event-driven sense classifying copied technical snippets with mandatory secret redaction."""

    def __init__(self, *, dedupe_window_s: float = 60.0, clock: Callable[[], float] = time.monotonic, clipboard_reader: Callable[[], str | None] | None = None) -> None:
        self._dedupe_window_s = max(0.0, float(dedupe_window_s))
        self._clock = clock
        self._clipboard_reader = clipboard_reader or read_os_clipboard
        self._ctx: PluginContext | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._active_window_title = self._active_app_name = ""
        self._last_signal: dict[str, Any] | None = None
        self._seen: dict[str, float] = {}

    @property
    def last_signal(self) -> dict[str, Any] | None:
        return dict(self._last_signal) if self._last_signal is not None else None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        if "dedupe_window_s" in (ctx.config or {}):
            self._dedupe_window_s = max(0.0, float(ctx.config["dedupe_window_s"]))
        if ctx.bus is not None:
            self._unsubs.append(ctx.bus.subscribe("sense.window.changed", self._on_window_changed))
            self._unsubs.append(ctx.bus.subscribe("sense.clipboard.changed", self._on_clipboard_changed))
            self._unsubs.append(ctx.bus.subscribe("recall.snapshot.recorded", self._on_recall_snapshot))

    async def stop(self) -> None:
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        self._ctx = None

    def _on_window_changed(self, ev: Event) -> None:
        p = ev.payload if isinstance(ev.payload, dict) else {}
        self._active_window_title = str(p.get("window_title") or p.get("title") or "")
        self._active_app_name = str(p.get("app_name") or p.get("app") or p.get("process") or "")
    def _on_clipboard_changed(self, ev: Event) -> None:
        p = ev.payload if isinstance(ev.payload, dict) else {}
        t, a = p.get("window_title", p.get("title")), p.get("app_name", p.get("app"))
        self.ingest(str(p.get("text") or p.get("content") or ""), window_title=None if t is None else str(t), app_name=None if a is None else str(a))
    def _on_recall_snapshot(self, ev: Event) -> None:
        snap = (ev.payload or {}).get("snapshot") if isinstance(ev.payload, dict) and isinstance(ev.payload.get("snapshot"), dict) else {}
        if str(snap.get("kind") or "") == "clipboard":
            self.ingest(str(snap.get("content") or ""), window_title=str(snap.get("window_title") or "") or None, app_name=str(snap.get("app_name") or "") or None)

    def ingest(self, text: str, *, window_title: str | None = None, app_name: str | None = None, bus: Any = None, force: bool = False) -> dict[str, Any]:
        """Classify a clipboard snippet safely, deduplicate, and emit on the EventBus."""
        eff_title = self._active_window_title if window_title is None else window_title
        eff_app = self._active_app_name if app_name is None else app_name
        result = classify_clipboard_snippet(text, window_title=eff_title, app_name=eff_app)
        if result.get("skipped") or result.get("category") not in _CLASSIFIABLE_CATEGORIES:
            return result
        fp, now = str(result.get("fingerprint") or ""), float(self._clock())
        if not force and fp and self._dedupe_window_s > 0.0 and (prev := self._seen.get(fp)) is not None and (now - prev) < self._dedupe_window_s:
            return {**result, "deduped": True}
        if fp:
            self._seen[fp] = now
            if len(self._seen) > MAX_SEEN_FINGERPRINTS:
                self._seen.pop(min(self._seen, key=self._seen.__getitem__), None)
        self._last_signal = dict(result)
        target_bus = bus if bus is not None else (self._ctx.bus if self._ctx is not None else None)
        if target_bus is not None:
            try:
                target_bus.emit_nowait(Event(topic="sense.clipboard.classified", payload=dict(result), source="semantic_clipboard", priority=Priority.LOW))
            except Exception:
                pass
        return result

    def capture_live(self, *, window_title: str | None = None, app_name: str | None = None, bus: Any = None) -> dict[str, Any]:
        """Perform a single on-demand OS clipboard read and classify it."""
        text = self._clipboard_reader()
        return _skipped("clipboard_unavailable") if text is None else self.ingest(text, window_title=window_title, app_name=app_name, bus=bus)


class ForesightClipboardAdapter:
    """Adapter bridging SemanticClipboardSense and ForesightEngine with single-source classification."""

    def __init__(self, *, bus: Any = None, sense: SemanticClipboardSense | None = None) -> None:
        self._sense, self._lock, self._latest_signal, self._unsub = sense, threading.RLock(), None, None
        if bus is not None and callable(sub := getattr(bus, "subscribe", None)):
            try:
                self._unsub = sub("sense.clipboard.classified", self._on_classified)
            except Exception:
                self._unsub = None

    def _on_classified(self, ev: Any) -> None:
        p = getattr(ev, "payload", None)
        if isinstance(p, dict) and not p.get("skipped") and p.get("category") in _CLASSIFIABLE_CATEGORIES:
            with self._lock:
                self._latest_signal = dict(p)

    def close(self) -> None:
        with self._lock:
            unsub, self._unsub = self._unsub, None
        if callable(unsub):
            try:
                unsub()
            except Exception:
                pass

    def resolve_signal(
        self, *, clipboard_text: str | None = None, clipboard_window_title: str = "", clipboard_app_name: str = "",
        clipboard_sense: SemanticClipboardSense | None = None, recent_snaps: Sequence[Mapping[str, Any]] = (),
        recall_engine: Any = None, read_clipboard: bool = False,
    ) -> dict[str, Any] | None:
        def _ok(sig: Any) -> dict[str, Any] | None:
            return dict(sig) if isinstance(sig, dict) and not sig.get("skipped") and sig.get("category") in _CLASSIFIABLE_CATEGORIES else None
        if clipboard_text is not None:
            return _ok(classify_clipboard_snippet(clipboard_text, window_title=clipboard_window_title, app_name=clipboard_app_name))
        eff_sense = clipboard_sense or self._sense
        if eff_sense is not None:
            if (sig := _ok(eff_sense.last_signal)) is not None:
                return sig
            if read_clipboard and (sig := _ok(eff_sense.capture_live(window_title=clipboard_window_title, app_name=clipboard_app_name))) is not None:
                return sig
        elif read_clipboard and (sig := _ok(SemanticClipboardSense().capture_live(window_title=clipboard_window_title, app_name=clipboard_app_name))) is not None:
            return sig
        with self._lock:
            if (cached := _ok(self._latest_signal)) is not None:
                return cached
        clip_snaps = [s for s in recent_snaps if str(s.get("kind") or "") == "clipboard"]
        if not clip_snaps and recall_engine is not None and callable(get_clip := getattr(recall_engine, "get_clipboard_history", None)):
            try:
                clip_snaps = list(get_clip(limit=3) or [])
            except Exception:
                clip_snaps = []
        for snap in clip_snaps:
            if (sig := _ok(classify_clipboard_snippet(str(snap.get("content") or ""), window_title=str(snap.get("window_title") or ""), app_name=str(snap.get("app_name") or "")))) is not None:
                return sig
        return None

    def build_candidate(self, signal: Mapping[str, Any]) -> dict[str, Any] | None:
        cat = str(signal.get("category") or "")
        summary = " ".join(str(signal.get("summary") or "").split())[:140]
        meta = signal.get("metadata") if isinstance(signal.get("metadata"), Mapping) else {}
        note = " (secrets redacted)" if signal.get("redacted") else ""
        if cat == "traceback":
            exc_t = str(meta.get("exception_type") or "error")[:48]
            return {"action_kind": "debug_clipboard_traceback", "title": f"Diagnose copied traceback: {exc_t}", "rationale": f"Clipboard contains a {meta.get('runtime', 'runtime')} traceback{note}: {summary}", "base_score": 0.86, "signals": ["clipboard", "traceback"], "prompt_payload": f"Diagnose this copied traceback{note}: {summary}", "route_hint": "chat"}
        if cat == "sql_error":
            eng = str(meta.get("engine") or "SQL")[:24].upper()
            return {"action_kind": "debug_clipboard_sql_error", "title": f"Fix copied {eng} error", "rationale": f"Clipboard contains a {eng} error{note}: {summary}", "base_score": 0.84, "signals": ["clipboard", "sql_error"], "prompt_payload": f"Diagnose and fix this copied {eng} error{note}: {summary}", "route_hint": "chat"}
        if cat == "doc_url":
            url, dom = str(meta.get("url") or summary)[:160], str(meta.get("domain") or "doc URL")[:60]
            return {"action_kind": "integrate_clipboard_doc_url", "title": f"Summarize & apply copied docs from {dom}", "rationale": f"Clipboard contains a documentation URL{note}: {url}", "base_score": 0.73, "signals": ["clipboard", "doc_url"], "prompt_payload": f"Fetch and summarize how to apply this copied documentation URL{note}: {url}", "route_hint": "chat"}
        if cat == "json_blob":
            return {"action_kind": "inspect_clipboard_json", "title": f"Inspect copied {summary[:80]}", "rationale": f"Clipboard contains structured JSON{note}.", "base_score": 0.72, "signals": ["clipboard", "json"], "prompt_payload": f"Inspect and validate this copied {summary}{note}.", "route_hint": "chat"}
        return None
