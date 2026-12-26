from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from core.research import enqueue_research_brief

logger = logging.getLogger("kiri.synapses.browser_bridge_research")

_DOC_DOMAINS: frozenset[str] = frozenset({
    "stackoverflow.com", "stackexchange.com", "github.com", "docs.python.org",
    "developer.mozilla.org", "readthedocs.io", "readthedocs.org", "learn.microsoft.com",
    "devdocs.io", "npmjs.com", "pypi.org", "crates.io", "pkg.go.dev", "react.dev",
    "nextjs.org", "vitejs.dev", "typescriptlang.org", "fastapi.tiangolo.com",
    "pydantic.dev", "sqlalchemy.org", "pytest.org", "sqlite.org", "postgresql.org",
    "doc.rust-lang.org", "kubernetes.io",
})
_DOC_PATH_RE = re.compile(
    r"/(?:docs?|documentation|api|reference|issues?|discussions?|questions?|manual|guide|troubleshooting)(?:/|$|\?)",
    re.IGNORECASE,
)
_ERROR_MARKER_RE = re.compile(
    r"\b(TypeError|ValueError|KeyError|AttributeError|ImportError|ModuleNotFoundError|"
    r"SyntaxError|RuntimeError|ReferenceError|AssertionError|OSError|PermissionError|"
    r"ConnectionError|TimeoutError|Traceback|EADDRINUSE|ECONNREFUSED|ENOENT|EPERM|"
    r"CORS|404|500|502|503|panic|segfault|deadlock|hydration|stack\s+overflow|"
    r"exception|error|crash|failed)\b",
    re.IGNORECASE,
)
_LOCAL_DEV_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_SITE_SUFFIX_RE = re.compile(
    r"\s*[-|—–]\s*(?:Stack\s+Overflow|GitHub|MDN(?:\s+Web\s+Docs)?|Python\s+[\d.]+\s+documentation|"
    r"Read\s+the\s+Docs|Microsoft\s+Learn|Documentation|Docs|PyPI|npm|Reddit)\s*$",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{2,}")
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "your", "have", "has",
    "how", "why", "when", "what", "where", "cannot", "could", "would", "should",
    "not", "are", "was", "were", "been", "being", "into", "about", "after", "before",
    "over", "under", "using", "use", "used", "fix", "help", "issue", "issues",
    "question", "questions", "page", "tab", "http", "https", "www", "com", "org",
    "net", "html", "docs", "doc", "documentation", "reference", "guide", "manual",
    "api", "python", "github", "stackoverflow", "mdn", "mozilla", "localhost",
})


def _extract_domain(raw_domain: str, url: str) -> str:
    dom = str(raw_domain or "").strip().lower()
    if not dom and url:
        try:
            dom = (urlsplit(url).hostname or "").strip().lower()
        except Exception:
            dom = ""
    return dom[4:] if dom.startswith("www.") else dom


def _extract_topic_tokens(title: str, url: str) -> list[str]:
    cleaned_title = _SITE_SUFFIX_RE.sub("", title).strip()
    path_text = ""
    if url:
        try:
            path_text = urlsplit(url).path.replace("/", " ").replace("-", " ").replace("_", " ")
        except Exception:
            path_text = ""
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(f"{cleaned_title} {path_text}"):
        tok = raw.strip("._-").lower()
        if len(tok) < 3 or tok in _STOPWORDS or tok.isdigit() or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
        if len(tokens) >= 10:
            break
    return tokens


def classify_tab_signal(tab: Mapping[str, Any]) -> dict[str, Any]:
    """Classify an active browser tab payload for doc, error, and local-dev signals."""
    tab_id = int(tab.get("tab_id") or 0)
    window_id = int(tab.get("window_id") or 0)
    title = str(tab.get("title") or "").strip()
    url = str(tab.get("url") or "").strip()
    domain = _extract_domain(str(tab.get("domain") or ""), url)
    low_url = url.lower()

    path = ""
    if url:
        try:
            path = urlsplit(url).path or ""
        except Exception:
            path = ""

    is_doc = (
        any(domain == d or domain.endswith(f".{d}") for d in _DOC_DOMAINS) if domain else False
    ) or bool(_DOC_PATH_RE.search(path))
    is_dev_local = domain in _LOCAL_DEV_HOSTS or low_url.startswith(
        ("chrome-error://", "devtools://", "http://localhost", "http://127.0.0.1")
    )

    marker_seen: set[str] = set()
    error_markers: list[str] = []
    for match in _ERROR_MARKER_RE.findall(f"{title} {url}"):
        norm = re.sub(r"\s+", " ", match).strip()
        key = norm.lower()
        if key not in marker_seen:
            marker_seen.add(key)
            error_markers.append(norm)

    is_error = bool(error_markers) or low_url.startswith("chrome-error://")
    topic_tokens = _extract_topic_tokens(title, url)
    return {
        "tab_id": tab_id,
        "window_id": window_id,
        "title": title,
        "url": url,
        "domain": domain,
        "tab_key": f"{tab_id}:{(url or title).lower()[:160]}",
        "is_doc": is_doc,
        "is_error": is_error,
        "is_dev_local": is_dev_local,
        "is_relevant": bool(is_doc or is_error or is_dev_local),
        "error_markers": error_markers,
        "topic_tokens": topic_tokens,
    }


def synthesize_research_query(entries: Sequence[Mapping[str, Any]]) -> tuple[str, str, list[str], list[str]]:
    """Build a targeted troubleshooting query and dedup fingerprint from thrashing tabs."""
    marker_counts: Counter[str] = Counter()
    marker_canon: dict[str, str] = {}
    token_counts: Counter[str] = Counter()
    for entry in entries:
        for mk in entry.get("error_markers") or ():
            low = str(mk).lower()
            if low:
                marker_counts[low] += 1
                marker_canon.setdefault(low, str(mk))
        for tok in entry.get("topic_tokens") or ():
            low = str(tok).lower()
            if low and low not in marker_counts:
                token_counts[low] += 1

    top_markers = [marker_canon[k] for k, _ in marker_counts.most_common(3)]
    marker_low = {m.lower() for m in top_markers}
    top_tokens = [k for k, _ in token_counts.most_common(4) if k not in marker_low]
    parts = (["Fix", *top_markers] if top_markers else []) + top_tokens
    if not parts:
        parts = ["browser", "debugging"]
    if "troubleshooting" not in {p.lower() for p in parts}:
        parts.append("troubleshooting")
    fp_tokens = sorted({*(m.lower() for m in top_markers[:2]), *top_tokens[:3]})
    return " ".join(parts).strip(), "|".join(fp_tokens) or "generic|troubleshooting", top_markers, top_tokens


class BrowserBridgeResearchSynapse:
    """Detects rapid documentation/error tab thrashing and queues Key-2 research briefs."""

    def __init__(
        self,
        *,
        research_engine: Any = None,
        window_s: float = 90.0,
        switch_threshold: int = 3,
        min_distinct_tabs: int = 2,
        cooldown_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._research_engine = research_engine
        self._window_s = max(5.0, float(window_s))
        self._switch_threshold = max(2, int(switch_threshold))
        self._min_distinct_tabs = max(2, int(min_distinct_tabs))
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._lock = threading.RLock()
        self._history_by_window: dict[int, deque[dict[str, Any]]] = {}
        self._last_tab_key_by_window: dict[int, str] = {}
        self._cooldowns: dict[str, float] = {}
        self._total_events: int = 0
        self._briefs_queued: int = 0
        self._last_brief: dict[str, Any] | None = None

    def observe_tab_event(
        self,
        tab_payload: Mapping[str, Any],
        *,
        bus: Any = None,
        state: Any = None,
        research_engine: Any = None,
        thread_id: str = "default",
        auto_run: bool = False,
    ) -> dict[str, Any]:
        """Analyze one active-tab switch per window_id and enqueue a Key-2 brief on thrashing."""
        now = float(self._clock())
        signal = classify_tab_signal(tab_payload)
        win_id = int(signal["window_id"])
        with self._lock:
            self._total_events += 1
            if signal["tab_key"] and signal["tab_key"] == self._last_tab_key_by_window.get(win_id, ""):
                return {"triggered": False, "reason": "same_tab", "window_id": win_id, "signal": signal}
            self._last_tab_key_by_window[win_id] = signal["tab_key"]
            history = self._history_by_window.setdefault(win_id, deque(maxlen=64))
            cutoff = now - self._window_s
            while history and float(history[0]["ts"]) < cutoff:
                history.popleft()
            if not signal["is_relevant"]:
                return {"triggered": False, "reason": "non_doc_error_tab", "window_id": win_id, "signal": signal}
            history.append({**signal, "ts": now})
            window_entries = list(history)

        distinct_tabs = {e["tab_key"] for e in window_entries}
        error_count = sum(1 for e in window_entries if e["is_error"])
        doc_count = sum(1 for e in window_entries if e["is_doc"])
        n_switches = len(window_entries)
        if n_switches < self._switch_threshold or len(distinct_tabs) < self._min_distinct_tabs or (error_count < 1 and doc_count < 2):
            return {
                "triggered": False, "reason": "below_threshold", "window_id": win_id,
                "relevant_switches": n_switches, "distinct_tabs": len(distinct_tabs), "signal": signal,
            }

        query, fingerprint, top_markers, top_tokens = synthesize_research_query(window_entries)
        with self._lock:
            last_ts = self._cooldowns.get(fingerprint)
            if last_ts is not None and (now - last_ts) < self._cooldown_s:
                return {"triggered": False, "reason": "cooldown", "window_id": win_id, "fingerprint": fingerprint, "query": query, "signal": signal}
            self._cooldowns[fingerprint] = now

        density = min(1.0, n_switches / float(self._switch_threshold * 1.5))
        diversity = min(1.0, len(distinct_tabs) / float(self._min_distinct_tabs * 2.0))
        ratio = min(1.0, (error_count + doc_count * 0.5) / float(n_switches))
        thrash_score = round(min(1.0, density * 0.45 + diversity * 0.25 + ratio * 0.30), 3)
        domains = sorted({str(e["domain"]) for e in window_entries if e.get("domain")})
        context = {
            "window_id": win_id, "thrash_score": thrash_score, "relevant_switches": n_switches,
            "distinct_tabs": len(distinct_tabs), "error_count": error_count,
            "doc_count": doc_count, "error_markers": top_markers,
            "topic_tokens": top_tokens, "domains": domains,
            "recent_tabs": [{"title": str(e["title"])[:140], "url": str(e["url"])[:260], "domain": str(e["domain"])} for e in window_entries[-6:]],
        }
        reason = f"Detected {n_switches} doc/error tab switches in window {win_id} across {len(distinct_tabs)} distinct tabs (score={thrash_score:.2f})"
        engine = research_engine or self._research_engine
        brief_kwargs = {
            "source": "browser_bridge_research_synapse", "reason": reason, "depth": "standard",
            "max_sources": 6, "priority": "key2_background", "fingerprint": fingerprint,
            "context": context, "bus": bus, "thread_id": thread_id, "auto_run": auto_run,
        }
        enq = (
            engine.enqueue_research_brief(query, **brief_kwargs)
            if engine is not None
            else enqueue_research_brief(query, **brief_kwargs)
        )
        result = {
            "triggered": True, "queued": bool(enq.get("queued")), "deduplicated": bool(enq.get("deduplicated")),
            "query": query, "fingerprint": fingerprint, "thrash_score": thrash_score,
            "error_markers": top_markers, "domains": domains,
            "brief": enq.get("brief"), "queue_depth": int(enq.get("queue_depth") or 0),
        }
        with self._lock:
            if result["queued"]:
                self._briefs_queued += 1
            self._last_brief = dict(result)
        if state is not None and hasattr(state, "set_fact"):
            try:
                state.set_fact("research.last_proactive_brief", {
                    "query": query, "fingerprint": fingerprint, "thrash_score": thrash_score,
                    "brief_id": str((enq.get("brief") or {}).get("brief_id") or ""), "domains": domains,
                })
            except Exception:
                logger.debug("Failed to update state fact research.last_proactive_brief", exc_info=True)
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                from core.bus import Event, Priority
                bus.emit_nowait(Event(topic="synapse.browser_research.brief_queued", payload=result, source="browser_bridge_research_synapse", priority=Priority.NORMAL))
            except Exception as exc:
                logger.debug("Failed to emit synapse.browser_research.brief_queued: %s", exc)
        return result

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total_events": self._total_events,
                "window_entries": sum(len(q) for q in self._history_by_window.values()),
                "tracked_windows": len(self._history_by_window),
                "briefs_queued": self._briefs_queued, "tracked_fingerprints": len(self._cooldowns),
                "last_brief": dict(self._last_brief) if self._last_brief is not None else None,
            }

    def reset(self) -> None:
        with self._lock:
            self._history_by_window.clear()
            self._last_tab_key_by_window.clear()
            self._cooldowns.clear()
            self._total_events = 0
            self._briefs_queued = 0
            self._last_brief = None
