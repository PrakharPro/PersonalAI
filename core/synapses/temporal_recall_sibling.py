"""Sibling module encapsulating sense-bus ingestion, REM consolidation/avoidance, and activity rollups for TemporalRecallEngine."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.cognition import rem_failure_consolidation_synapse
from core.rag import rem_recall_synapse

logger = logging.getLogger("kiri.synapses.temporal_recall_sibling")


def extract_domain(url: str) -> str:
    """Extract normalized lowercase hostname (without leading `www.`) from a URL."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.netloc or "").strip().lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def is_low_signal_window(app_name: str, window_title: str, content: str = "") -> bool:
    """Return True for idle shell/host window transitions that add noise to temporal recall."""
    app_low = str(app_name or "").strip().lower()
    title_low = str(window_title or "").strip().lower()
    body_low = str(content or "").strip().lower()
    if app_low == "explorer.exe" and title_low in ("", "program manager", "system tray overflow window."):
        return True
    if app_low == "pythonw.exe" and title_low in ("", "pythonw"):
        return True
    if body_low in (
        "explorer.exe",
        "explorer.exe — program manager",
        "explorer.exe — system tray overflow window.",
        "pythonw.exe — pythonw",
    ):
        return True
    return False


class TemporalRecallSibling:
    """Cohesive helper owning bus capture, REM consolidation/avoidance, and activity rollups."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def attach_bus(self, bus: Any) -> None:
        """Subscribe to desktop window & active browser tab sense events to auto-populate recall."""
        if bus is None:
            return
        bus_id = id(bus)
        if self._engine._attached_bus_id == bus_id:
            return
        self._engine._bus = bus
        self._engine._attached_bus_id = bus_id

        def _on_window_changed(ev: Any) -> None:
            try:
                payload = getattr(ev, "payload", None)
                if not isinstance(payload, dict):
                    return
                app = str(
                    payload.get("app_name")
                    or payload.get("app")
                    or payload.get("process")
                    or payload.get("exe")
                    or ""
                ).strip()
                title = str(payload.get("window_title") or payload.get("title") or "").strip()
                body = str(payload.get("content") or payload.get("text") or payload.get("ocr_text") or "").strip()
                if not body:
                    body = " — ".join(p for p in (app, title) if p)
                if not body or is_low_signal_window(app, title, body):
                    return
                self._engine.record_snapshot("window", body, app_name=app, window_title=title)
            except Exception as exc:
                logger.debug("recall window handler error: %s", exc)

        def _on_browser_tab(ev: Any) -> None:
            try:
                payload = getattr(ev, "payload", None)
                if not isinstance(payload, dict):
                    return
                url = str(payload.get("url") or payload.get("href") or "").strip()
                title = str(
                    payload.get("title") or payload.get("tab_title") or payload.get("window_title") or ""
                ).strip()
                app = str(payload.get("app_name") or payload.get("browser") or "Browser").strip()
                body = str(payload.get("content") or payload.get("snippet") or payload.get("text") or "").strip()
                if not body:
                    body = "\n".join(p for p in (title, url) if p)
                if not body and not url:
                    return
                self._engine.record_snapshot("browser", body, app_name=app, window_title=title, url=url)
            except Exception as exc:
                logger.debug("recall browser handler error: %s", exc)

        try:
            bus.subscribe("sense.window.changed", _on_window_changed)
            bus.subscribe("sense.browser.active_tab", _on_browser_tab)
        except Exception as exc:
            logger.debug("Failed to attach TemporalRecallEngine to bus: %s", exc)

    def consolidate_and_avoid(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        limit: int,
        consolidate: bool = True,
        include_superseded: bool = False,
        workspace_root: Path | str | None = None,
        now_dt: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Surface REM-consolidated episodes, rank candidates, and persist/merge failure-avoidance rules."""
        if consolidate and candidates:
            eff_root = workspace_root if workspace_root is not None else self._engine.workspace_root
            surfaced = rem_recall_synapse.surface_consolidated_recall(
                candidates,
                query=query,
                workspace_root=eff_root,
                include_superseded=include_superseded,
                now=now_dt,
            )
            ranked = sorted(
                surfaced,
                key=lambda item: (
                    float(item.get("score") or 0.0),
                    1 if item.get("rem_consolidated") else 0,
                    float(item.get("rem_salience") or 0.0),
                    str(item.get("created_at") or ""),
                    int(item.get("id") or 0),
                ),
                reverse=True,
            )
            final_results = ranked[:limit]
        else:
            ranked = sorted(
                candidates,
                key=lambda item: (
                    float(item.get("score") or 0.0),
                    str(item.get("created_at") or ""),
                    int(item.get("id") or 0),
                ),
                reverse=True,
            )
            final_results = ranked[:limit]

        prev_report = self._engine._last_avoidance_report
        prev_loops = list(prev_report.get("persisted_loops") or ())
        prev_markers = list(prev_report.get("markers") or ())
        try:
            report = dict(
                rem_failure_consolidation_synapse.persist_avoidance_to_episodic(
                    query=query,
                    recall_results=final_results,
                    autopsy_engine=self._engine._autopsy_engine,
                    memory_store=self._engine._memory_store,
                    now=now_dt,
                )
            )
            report["ok"] = True
            self._engine._last_avoidance_report = report
            surfaced_rules = report.get("surfaced_rules") or ()
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.warning("REM failure consolidation persist hook failed: %s", exc)
            self._engine._last_avoidance_report = {
                "ok": False,
                "error": err_msg,
                "persisted_count": len(prev_loops),
                "persisted_loops": prev_loops,
                "surfaced_rules": [],
                "markers": prev_markers,
                "checked_rules": 0,
            }
            fallback_meta = {
                "error": err_msg,
                "persisted_loops": prev_loops,
                "markers": prev_markers,
            }
            return [{**item, "rem_avoidance_fallback": fallback_meta} for item in final_results]

        if surfaced_rules:
            try:
                final_results = rem_failure_consolidation_synapse.merge_surfaced_avoidance(
                    final_results, surfaced_rules, limit=limit
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                logger.warning("REM failure consolidation merge hook failed: %s", exc)
                self._engine._last_avoidance_report["ok"] = False
                self._engine._last_avoidance_report["error"] = err_msg
                fallback_meta = {
                    "error": err_msg,
                    "persisted_loops": list(report.get("persisted_loops") or ()),
                    "markers": list(report.get("markers") or ()),
                }
                combined = [dict(r) for r in surfaced_rules] + [dict(r) for r in final_results]
                final_results = [{**item, "rem_avoidance_fallback": fallback_meta} for item in combined[:limit]]
        return final_results

    def summarize_activity(self, *, hours: float, cutoff_iso: str) -> dict[str, Any]:
        """Aggregate captured snapshot counts, top apps/domains, and deduplicated highlights."""
        with self._engine._lock:
            conn = self._engine._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM recall_snapshots
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                """,
                (cutoff_iso,),
            ).fetchall()

        by_kind: Counter[str] = Counter()
        app_counts: Counter[str] = Counter()
        domain_counts: Counter[str] = Counter()
        highlights: list[dict[str, Any]] = []
        seen_highlight_keys: set[tuple[str, str]] = set()

        for r in rows:
            k = str(r["kind"])
            app = str(r["app_name"] or "").strip()
            url = str(r["url"] or "").strip()
            by_kind[k] += 1
            if app:
                app_counts[app] += 1
            dom = extract_domain(url)
            if dom:
                domain_counts[dom] += 1
            if len(highlights) < 10:
                hkey = (k, str(r["content_hash"]))
                if hkey not in seen_highlight_keys:
                    seen_highlight_keys.add(hkey)
                    highlights.append(self._engine._row_to_snapshot(r))

        return {
            "hours": hours,
            "total_snapshots": len(rows),
            "by_kind": dict(by_kind),
            "top_apps": [{"app_name": name, "count": cnt} for name, cnt in app_counts.most_common(8)],
            "top_domains": [{"domain": dom, "count": cnt} for dom, cnt in domain_counts.most_common(8)],
            "recent_highlights": highlights,
        }
