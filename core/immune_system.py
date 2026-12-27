from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
import uuid

from core.security.arena_admission_redact_hook import redact_arena_admission
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("kiri.immune")

DEFAULT_LEDGER_PATH = Path("data/immune_ledger.json")
DEFAULT_DATA_DIR = Path("data")
DEFAULT_WAL_THRESHOLD_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_STALE_TMP_AGE_S = 3600.0  # 1 hour
MAX_INCIDENTS = 100

_NORM_WS_RE = re.compile(r"\s+")
_NORM_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_NORM_LINE_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_error_signature(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    picked = lines[-1] if lines else txt
    picked = _NORM_HEX_RE.sub("0xADDR", picked)
    picked = _NORM_LINE_RE.sub("line N", picked)
    picked = _NORM_WS_RE.sub(" ", picked)
    return picked[:220]


def _is_expired_cooldown(expiry: Any, *, now_mono: float, now_wall: float) -> bool:
    try:
        val = float(expiry)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(val):
        return True
    # Distinguish wall-clock epoch seconds (~1.7e9) from monotonic uptime seconds
    if val > 1_000_000_000.0:
        return val <= now_wall
    return val <= now_mono


class ImmuneSystem:
    """Autonomous self-healing immune system monitoring SQLite DBs, forged tools, cooldowns, faults, and temp hygiene."""

    def __init__(
        self,
        ledger_path: Path | str = DEFAULT_LEDGER_PATH,
        *,
        data_dir: Path | str = DEFAULT_DATA_DIR,
        wal_threshold_bytes: int = DEFAULT_WAL_THRESHOLD_BYTES,
        stale_tmp_age_s: float = DEFAULT_STALE_TMP_AGE_S,
        interval_s: float = 300.0,
        tool_forge: Any = None,
        brain: Any = None,
        mission_engine: Any = None,
        experience_engine: Any = None,
        bus: Any = None,
        autopsy_engine: Any = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.data_dir = Path(data_dir)
        self.wal_threshold_bytes = max(1, int(wal_threshold_bytes))
        self.stale_tmp_age_s = max(0.0, float(stale_tmp_age_s))
        self.interval_s = max(5.0, float(interval_s))
        self._tool_forge = tool_forge
        self._brain = brain
        self._mission_engine = mission_engine
        self._experience_engine = experience_engine
        self._autopsy_engine = autopsy_engine
        self._quarantine_listeners: list[Any] = []
        self._bus: Any = None
        self._attached_bus_id: int | None = None
        self._lock = threading.RLock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

        self._health_score: int = 100
        self._status: str = "healthy"
        self._last_check: dict[str, Any] | None = None
        self._total_healed: int = 0
        self._incidents: list[dict[str, Any]] = []
        self._error_clusters: dict[str, dict[str, Any]] = {}
        self._arena_failure_signatures: dict[str, dict[str, Any]] = {}
        self._isolated_paths: dict[str, dict[str, Any]] = {}

        self._load_ledger()
        if bus is not None:
            self.attach_bus(bus)

    def _load_ledger(self) -> None:
        with self._lock:
            if not self.ledger_path.exists():
                return
            try:
                raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return
                self._health_score = int(raw.get("health_score", 100))
                self._status = str(raw.get("status", "healthy"))
                self._last_check = raw.get("last_check") if isinstance(raw.get("last_check"), dict) else None
                self._total_healed = int(raw.get("total_healed", 0))
                inc = raw.get("healed_incidents")
                if isinstance(inc, list):
                    self._incidents = [i for i in inc if isinstance(i, dict)][-MAX_INCIDENTS:]
                clusters = raw.get("error_clusters")
                if isinstance(clusters, dict):
                    self._error_clusters = {
                        str(k): dict(v) for k, v in clusters.items() if isinstance(v, dict)
                    }
                elif isinstance(clusters, list):
                    self._error_clusters = {
                        str(c.get("signature", "")): dict(c)
                        for c in clusters
                        if isinstance(c, dict) and c.get("signature")
                    }
                arena_sigs = raw.get("arena_failure_signatures")
                if isinstance(arena_sigs, dict):
                    self._arena_failure_signatures = {
                        str(k): dict(v) for k, v in arena_sigs.items() if isinstance(v, dict)
                    }
                isolated = raw.get("isolated_paths")
                if isinstance(isolated, dict):
                    self._isolated_paths = {
                        str(k): dict(v) for k, v in isolated.items() if isinstance(v, dict)
                    }
            except Exception as exc:
                logger.debug("Failed to load immune ledger %s: %s", self.ledger_path, exc)

    def _save_ledger(self) -> None:
        with self._lock:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "health_score": self._health_score,
                "status": self._status,
                "last_check": self._last_check,
                "total_healed": self._total_healed,
                "healed_incidents": self._incidents[-MAX_INCIDENTS:],
                "error_clusters": self._error_clusters,
                "arena_failure_signatures": self._arena_failure_signatures,
                "isolated_paths": self._isolated_paths,
                "updated_at": _utc_now_iso(),
            }
            swap_path = self.ledger_path.with_suffix(".json.swap")
            swap_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(swap_path, self.ledger_path)

    def _emit_event(self, topic: str, payload: dict[str, Any], *, bus: Any = None) -> None:
        target = bus if bus is not None else self._bus
        if target is None:
            return
        try:
            from core.bus import Event, Priority

            target.emit_nowait(
                Event(topic=topic, payload=payload, source="immune", priority=Priority.LOW)
            )
        except Exception:
            pass

    def attach_quarantine_listener(self, listener: Any) -> None:
        """Register an idempotent callback invoked whenever ImmuneSystem quarantines a threat."""
        if not callable(listener):
            return
        with self._lock:
            if listener not in self._quarantine_listeners:
                self._quarantine_listeners.append(listener)

    def _dispatch_quarantine_verdict(self, verdict: dict[str, Any]) -> list[dict[str, Any]]:
        """Dispatch a secret-redacted quarantine verdict to listeners or the default autopsy engine."""
        safe_verdict = redact_arena_admission(dict(verdict), stage="immune_autopsy")
        with self._lock:
            listeners = list(self._quarantine_listeners)
            autopsy_engine = self._autopsy_engine
        results: list[dict[str, Any]] = []
        if listeners:
            for listener in listeners:
                try:
                    res = listener(safe_verdict)
                    if isinstance(res, dict):
                        results.append(res)
                except Exception as exc:
                    logger.debug("Quarantine listener error: %s", exc)
            return results
        if autopsy_engine is not None:
            try:
                from core.synapses import immune_autopsy_synapse

                res = immune_autopsy_synapse.on_quarantine_verdict(
                    safe_verdict, autopsy_engine=autopsy_engine
                )
                if isinstance(res, dict):
                    results.append(res)
            except Exception as exc:
                logger.debug("Default quarantine autopsy hook error: %s", exc)
        return results

    def _append_incident(self, kind: str, summary: str, *, details: dict[str, Any] | None = None, healed: bool = True) -> dict[str, Any]:
        safe_summary = str(redact_arena_admission(summary, stage="immune_incident"))
        safe_details = redact_arena_admission(dict(details or {}), stage="immune_incident")
        inc = {
            "id": f"inc_{uuid.uuid4().hex[:10]}",
            "kind": kind,
            "summary": safe_summary,
            "healed": bool(healed),
            "details": safe_details if isinstance(safe_details, dict) else {},
            "timestamp": _utc_now_iso(),
        }
        with self._lock:
            self._incidents.append(inc)
            if len(self._incidents) > MAX_INCIDENTS:
                self._incidents = self._incidents[-MAX_INCIDENTS:]
            if healed:
                self._total_healed += 1
        return inc

    def attach_bus(self, bus: Any) -> None:
        """Subscribe to runtime fault topics and cluster recurring error signatures."""
        if bus is None:
            return
        bid = id(bus)
        if self._attached_bus_id == bid:
            return
        self._bus = bus
        self._attached_bus_id = bid

        def _on_fault(ev: Any) -> None:
            try:
                topic = str(getattr(ev, "topic", "") or "")
                payload = getattr(ev, "payload", None)
                if not isinstance(payload, dict):
                    return
                if topic == "mission.run.finished":
                    if payload.get("ok") is True and not payload.get("error"):
                        return
                    if str(payload.get("status") or "").lower() in ("completed", "ok", "success") and not payload.get("error"):
                        return
                raw_err = (
                    payload.get("error")
                    or payload.get("message")
                    or payload.get("exception")
                    or payload.get("reason")
                    or ""
                )
                sig = _normalize_error_signature(str(raw_err))
                if not sig:
                    return
                self._record_fault_occurrence(sig, topic=topic, sample=payload)
            except Exception as exc:
                logger.debug("Immune fault handler error: %s", exc)

        try:
            bus.subscribe("tool.failed", _on_fault)
            bus.subscribe("worker.job.failed", _on_fault)
            bus.subscribe("mission.run.finished", _on_fault)
            bus.subscribe("*.error", _on_fault)
        except Exception as exc:
            logger.debug("Failed to subscribe ImmuneSystem to bus: %s", exc)

    def _record_fault_occurrence(self, sig: str, *, topic: str, sample: dict[str, Any]) -> None:
        now = _utc_now_iso()
        escalated_now = False
        with self._lock:
            entry = self._error_clusters.get(sig)
            if entry is None:
                entry = {
                    "signature": sig,
                    "topic": topic,
                    "count": 1,
                    "first_seen": now,
                    "last_seen": now,
                    "escalated": False,
                }
                self._error_clusters[sig] = entry
            else:
                entry["count"] = int(entry.get("count", 0)) + 1
                entry["last_seen"] = now
                entry["topic"] = topic

            if int(entry["count"]) >= 3 and not entry.get("escalated"):
                entry["escalated"] = True
                escalated_now = True
                self._append_incident(
                    "fault_cluster_detected",
                    f"Recurring fault cluster ({entry['count']}x on {topic}): {sig}",
                    details={"signature": sig, "topic": topic, "count": entry["count"]},
                    healed=False,
                )
            self._save_ledger()

        if escalated_now:
            self._escalate_cluster(sig, topic=topic, sample=sample)

    def _escalate_cluster(self, sig: str, *, topic: str, sample: dict[str, Any]) -> None:
        # Optionally feed diagnostic knowledge into ExperienceEngine & MissionEngine
        if self._experience_engine is not None:
            try:
                self._experience_engine.upsert_entity(
                    sig[:100],
                    kind="concept",
                    description=f"Recurring runtime fault on {topic}",
                )
            except Exception:
                pass
        if self._mission_engine is not None:
            try:
                add_finding = getattr(self._mission_engine, "add_finding", None)
                list_missions = getattr(self._mission_engine, "list_missions", None)
                if callable(add_finding) and callable(list_missions):
                    missions = list_missions() or []
                    if missions:
                        mid = missions[0].get("id")
                        if mid is not None:
                            add_finding(
                                mid,
                                urgency="actionable",
                                title=f"Recurring fault cluster: {sig[:72]}",
                                summary=f"Detected 3+ occurrences on '{topic}': {sig}",
                            )
            except Exception:
                pass
        self._emit_event(
            "immune.fault_cluster",
            {"signature": sig, "topic": topic, "sample_keys": list(sample.keys())[:8]},
        )

    def register_arena_failure_signature(
        self,
        *,
        signature_id: str,
        code_path: str = "",
        kind: str = "code",
        summary: str = "",
        severity: str = "high",
        breach_source: str = "verdict_vulnerable",
        run_id: str = "",
        threshold: int = 3,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Record an arena failure signature and isolate the code path once threshold is reached."""
        sig_id = str(signature_id or "").strip()
        if not sig_id:
            raise ValueError("signature_id must not be empty")
        norm_path = str(redact_arena_admission(code_path or "", stage="immune_arena_failure")).strip().replace("\\", "/")
        eff_kind = str(kind or "code").strip().lower() or "code"
        eff_severity = str(severity or "high").strip().lower() or "high"
        eff_source = str(breach_source or "verdict_vulnerable").strip().lower() or "verdict_vulnerable"
        eff_threshold = max(1, int(threshold))
        eff_summary = _normalize_error_signature(str(redact_arena_admission(summary, stage="immune_arena_failure"))) or f"arena_{eff_source}"
        isolation_key = norm_path or f"sig:{sig_id}"
        now, newly_isolated = _utc_now_iso(), False

        with self._lock:
            entry = self._arena_failure_signatures.get(sig_id)
            if entry is None:
                entry = {
                    "signature_id": sig_id, "isolation_key": isolation_key, "code_path": norm_path,
                    "kind": eff_kind, "severity": eff_severity, "summary": eff_summary,
                    "count": 1, "threshold": eff_threshold, "isolated": False,
                    "breach_sources": [eff_source], "run_ids": [str(run_id)] if run_id else [],
                    "first_seen": now, "last_seen": now,
                }
                self._arena_failure_signatures[sig_id] = entry
            else:
                entry["count"] = int(entry.get("count", 0)) + 1
                entry["last_seen"], entry["summary"], entry["severity"] = now, eff_summary, eff_severity
                entry["threshold"] = min(int(entry.get("threshold", eff_threshold) or eff_threshold), eff_threshold)
                if norm_path and not entry.get("code_path"):
                    entry["code_path"], entry["isolation_key"] = norm_path, norm_path
                entry["breach_sources"] = list(dict.fromkeys([*(entry.get("breach_sources") or ()), eff_source]))[-10:]
                if run_id:
                    entry["run_ids"] = list(dict.fromkeys([*(entry.get("run_ids") or ()), str(run_id)]))[-20:]

            linked = [s for s in self._arena_failure_signatures.values() if str(s.get("isolation_key") or "") == isolation_key]
            total_count = sum(int(s.get("count", 0) or 0) for s in linked)
            effective_threshold = min(eff_threshold, *(max(1, int(s.get("threshold", eff_threshold) or eff_threshold)) for s in linked))
            sig_ids = sorted(str(s.get("signature_id") or "") for s in linked if s.get("signature_id"))
            existing_rule = self._isolated_paths.get(isolation_key)
            was_active = bool(isinstance(existing_rule, dict) and existing_rule.get("active", False))
            is_isolated = was_active or (total_count >= effective_threshold)
            rule_out: dict[str, Any] | None = None
            if is_isolated:
                reason = f"Isolated '{isolation_key}' after {total_count} arena failure(s) (threshold={effective_threshold}, severity={eff_severity}): {eff_summary}"
                rule_payload = {
                    "isolation_key": isolation_key, "code_path": norm_path, "kind": eff_kind,
                    "severity": eff_severity, "reason": reason, "signature_ids": sig_ids,
                    "failure_count": total_count, "threshold": effective_threshold, "active": True,
                    "isolated_at": existing_rule.get("isolated_at", now) if (existing_rule and was_active) else now,
                    "last_seen": now,
                }
                self._isolated_paths[isolation_key] = rule_payload
                for s in linked:
                    s["isolated"] = True
                if not was_active:
                    newly_isolated = True
                    self._append_incident("arena_path_isolated", reason, details={"isolation_key": isolation_key, "signature_ids": sig_ids, "failure_count": total_count}, healed=True)
                rule_out = dict(rule_payload)
            self._save_ledger()

        receipt = {
            "signature_id": sig_id, "isolation_key": isolation_key, "code_path": norm_path,
            "count": total_count, "signature_count": int(entry.get("count", 1)),
            "threshold": effective_threshold, "isolated": is_isolated,
            "newly_isolated": newly_isolated, "rule": rule_out,
        }
        self._emit_event("immune.arena.failure_recorded", receipt, bus=bus)
        if newly_isolated:
            self._emit_event("immune.arena.isolated", receipt, bus=bus)
        if is_isolated:
            avoidance_results = self._dispatch_quarantine_verdict(
                {
                    **receipt,
                    "summary": eff_summary,
                    "severity": eff_severity,
                    "breach_source": eff_source,
                    "kind": eff_kind,
                    "quarantined": True,
                }
            )
            if avoidance_results:
                receipt["avoidance_rules"] = avoidance_results
        return receipt

    def is_path_isolated(self, target_or_path: str, *, signature_id: str = "") -> dict[str, Any] | None:
        """Return the active isolation rule matching ``target_or_path`` or ``signature_id``, if any."""
        needle_low = str(target_or_path or "").strip().replace("\\", "/").lower()
        sig_id = str(signature_id or "").strip()
        with self._lock:
            for key, rule in self._isolated_paths.items():
                if not isinstance(rule, dict) or not rule.get("active", False):
                    continue
                rule_key = str(rule.get("isolation_key") or key).lower()
                rule_path = str(rule.get("code_path") or "").strip().replace("\\", "/").lower()
                if sig_id and sig_id in {str(s) for s in (rule.get("signature_ids") or ())}:
                    return dict(rule)
                if needle_low and (needle_low == rule_key or (rule_path and (needle_low == rule_path or (len(rule_path) >= 4 and rule_path in needle_low)))):
                    return dict(rule)
        return None

    def list_isolated_paths(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """List arena-triggered isolation rules ordered by most recently seen."""
        with self._lock:
            items = [dict(r) for r in self._isolated_paths.values() if isinstance(r, dict) and (not active_only or bool(r.get("active", False)))]
        return sorted(items, key=lambda r: str(r.get("last_seen", "")), reverse=True)

    def release_isolated_path(self, isolation_key: str, *, bus: Any = None) -> bool:
        """Deactivate an active isolation rule so the path can be re-evaluated."""
        key = str(isolation_key or "").strip().replace("\\", "/")
        if not key:
            return False
        released = False
        with self._lock:
            rule = self._isolated_paths.get(key)
            if isinstance(rule, dict) and rule.get("active", False):
                rule["active"], rule["released_at"] = False, _utc_now_iso()
                for s in self._arena_failure_signatures.values():
                    if str(s.get("isolation_key") or "") == key:
                        s["isolated"] = False
                self._append_incident("arena_isolation_released", f"Released arena isolation for '{key}'", details={"isolation_key": key}, healed=True)
                self._save_ledger()
                released = True
        if released:
            self._emit_event("immune.arena.isolation_released", {"isolation_key": key}, bus=bus)
        return released

    def _discover_dbs(self, data_dir: Path, db_paths: list[Path | str] | None) -> list[Path]:
        if db_paths is not None:
            return [Path(p) for p in db_paths if Path(p).exists()]
        if not data_dir.exists() or not data_dir.is_dir():
            return []
        return sorted(p for p in data_dir.glob("*.db") if p.is_file())

    def _find_stale_tmps(self, data_dir: Path) -> list[Path]:
        if not data_dir.exists() or not data_dir.is_dir():
            return []
        now = time.time()
        stale: list[Path] = []
        for p in data_dir.rglob("*.tmp"):
            if not p.is_file():
                continue
            if p.name.startswith(".env"):
                continue
            try:
                age_s = now - p.stat().st_mtime
                if age_s >= self.stale_tmp_age_s:
                    stale.append(p)
            except OSError:
                continue
        return stale

    def _inspect_dbs(self, dbs: list[Path]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for dbp in dbs:
            wal_path = Path(f"{dbp}-wal")
            wal_bytes = 0
            try:
                if wal_path.exists():
                    wal_bytes = int(wal_path.stat().st_size)
            except OSError:
                wal_bytes = 0
            ok = True
            detail = "ok"
            try:
                conn = sqlite3.connect(str(dbp), timeout=2.0)
                try:
                    row = conn.execute("PRAGMA quick_check").fetchone()
                    val = str(row[0]).strip().lower() if row else "failed"
                    ok = val == "ok"
                    detail = val
                finally:
                    conn.close()
            except Exception as exc:
                ok = False
                detail = str(exc)
            results.append(
                {
                    "path": str(dbp),
                    "name": dbp.name,
                    "ok": ok,
                    "detail": detail,
                    "wal_bytes": wal_bytes,
                    "wal_bloated": wal_bytes > self.wal_threshold_bytes,
                }
            )
        return results

    def _inspect_forged_tools(self, tool_forge: Any) -> list[dict[str, Any]]:
        if tool_forge is None:
            return []
        checks: list[dict[str, Any]] = []
        try:
            tools = list(tool_forge.list_tools() or [])
        except Exception:
            return []
        for t in tools:
            if not isinstance(t, dict) or not t.get("enabled", True):
                continue
            name = str(t.get("name") or t.get("slug") or "").strip()
            if not name:
                continue
            try:
                res = tool_forge.test_tool(name)
                ok = bool(res.get("ok")) if isinstance(res, dict) else bool(res)
                err = str(res.get("error") or "") if isinstance(res, dict) else ""
            except Exception as exc:
                ok = False
                err = str(exc)
            checks.append({"name": name, "ok": ok, "error": err[:240]})
        return checks

    def _inspect_cooldowns(self, brain: Any) -> list[str]:
        if brain is None:
            return []
        cooldowns = getattr(brain, "_provider_cooldowns", None)
        if not isinstance(cooldowns, dict) or not cooldowns:
            return []
        now_mono = time.monotonic()
        now_wall = time.time()
        return [
            str(prov)
            for prov, exp in list(cooldowns.items())
            if _is_expired_cooldown(exp, now_mono=now_mono, now_wall=now_wall)
        ]

    def check_health(
        self,
        *,
        data_dir: Path | str | None = None,
        db_paths: list[Path | str] | None = None,
        tool_forge: Any = None,
        brain: Any = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Run non-destructive health diagnostics across DBs, forged tools, cooldowns, fault clusters, and temp files."""
        eff_dir = Path(data_dir) if data_dir is not None else self.data_dir
        eff_forge = tool_forge if tool_forge is not None else self._tool_forge
        eff_brain = brain if brain is not None else self._brain

        dbs = self._discover_dbs(eff_dir, db_paths)
        db_checks = self._inspect_dbs(dbs)
        forged_checks = self._inspect_forged_tools(eff_forge)
        expired_cooldowns = self._inspect_cooldowns(eff_brain)
        stale_tmps = self._find_stale_tmps(eff_dir)

        with self._lock:
            clusters = sorted(
                self._error_clusters.values(),
                key=lambda c: (int(c.get("count", 0)), str(c.get("last_seen", ""))),
                reverse=True,
            )

        score = 100
        for d in db_checks:
            if not d["ok"]:
                score -= 25
            if d["wal_bloated"]:
                score -= 8
        for f in forged_checks:
            if not f["ok"]:
                score -= 15
        escalated_count = sum(1 for c in clusters if int(c.get("count", 0)) >= 3)
        score -= min(30, escalated_count * 10)
        score -= min(12, len(stale_tmps) * 3)
        score = max(0, min(100, score))

        status = "healthy" if score >= 85 else ("degraded" if score >= 55 else "recovering")
        checked_at = _utc_now_iso()
        report = {
            "health_score": score,
            "status": status,
            "db_checks": db_checks,
            "forged_checks": forged_checks,
            "expired_cooldowns": expired_cooldowns,
            "error_clusters": clusters[:20],
            "isolated_paths": self.list_isolated_paths(active_only=True),
            "arena_failure_signatures_count": len(self._arena_failure_signatures),
            "stale_temps": len(stale_tmps),
            "checked_at": checked_at,
        }
        with self._lock:
            self._health_score = score
            self._status = status
            self._last_check = report
        self._emit_event("immune.heartbeat", report, bus=bus)
        return report

    def auto_heal(
        self,
        *,
        data_dir: Path | str | None = None,
        db_paths: list[Path | str] | None = None,
        tool_forge: Any = None,
        brain: Any = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Execute safe autonomous self-repair reflexes and persist healed incidents to ledger."""
        eff_dir = Path(data_dir) if data_dir is not None else self.data_dir
        eff_forge = tool_forge if tool_forge is not None else self._tool_forge
        eff_brain = brain if brain is not None else self._brain
        actions: list[dict[str, Any]] = []

        # 1. SQLite WAL truncation for bloated WAL files
        dbs = self._discover_dbs(eff_dir, db_paths)
        for dbp in dbs:
            wal_path = Path(f"{dbp}-wal")
            try:
                wal_bytes = int(wal_path.stat().st_size) if wal_path.exists() else 0
            except OSError:
                wal_bytes = 0
            if wal_bytes > self.wal_threshold_bytes:
                try:
                    conn = sqlite3.connect(str(dbp), timeout=3.0)
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    finally:
                        conn.close()
                    after_bytes = int(wal_path.stat().st_size) if wal_path.exists() else 0
                    inc = self._append_incident(
                        "wal_checkpoint",
                        f"Checkpointed bloated WAL on {dbp.name} ({wal_bytes} -> {after_bytes} bytes)",
                        details={"db": str(dbp), "before_bytes": wal_bytes, "after_bytes": after_bytes},
                    )
                    actions.append(inc)
                except Exception as exc:
                    logger.warning("WAL checkpoint failed for %s: %s", dbp, exc)

        # 2. Quarantine failing enabled forged tools
        avoidance_rules: list[dict[str, Any]] = []
        if eff_forge is not None:
            for chk in self._inspect_forged_tools(eff_forge):
                if not chk["ok"]:
                    tname = chk["name"]
                    try:
                        eff_forge.toggle_tool(tname, False)
                        inc = self._append_incident(
                            "forged_tool_quarantine",
                            f"Quarantined broken forged tool '{tname}' ({chk['error'] or 'test failed'})",
                            details={"tool": tname, "error": chk["error"]},
                        )
                        actions.append(inc)
                        avoidance_rules.extend(
                            self._dispatch_quarantine_verdict(
                                {
                                    "kind": "forged_tool_quarantine",
                                    "tool": tname,
                                    "error": chk["error"],
                                    "summary": inc["summary"],
                                    "quarantined": True,
                                    "isolated": True,
                                    "severity": "high",
                                }
                            )
                        )
                    except Exception as exc:
                        logger.warning("Failed to quarantine forged tool %s: %s", tname, exc)

        # 3. Clear expired/stale provider circuit-breaker cooldowns
        if eff_brain is not None:
            cooldowns = getattr(eff_brain, "_provider_cooldowns", None)
            if isinstance(cooldowns, dict) and cooldowns:
                expired = self._inspect_cooldowns(eff_brain)
                cleared: list[str] = []
                for prov in expired:
                    if prov in cooldowns:
                        cooldowns.pop(prov, None)
                        cleared.append(prov)
                if cleared:
                    inc = self._append_incident(
                        "cooldown_cleared",
                        f"Cleared expired provider cooldown(s): {', '.join(cleared)}",
                        details={"providers": cleared},
                    )
                    actions.append(inc)

        # 4. Clean up stale orphaned *.tmp files older than stale_tmp_age_s
        stale_tmps = self._find_stale_tmps(eff_dir)
        removed_tmps: list[str] = []
        for tmpf in stale_tmps:
            try:
                tmpf.unlink()
                removed_tmps.append(tmpf.name)
            except OSError:
                continue
        if removed_tmps:
            inc = self._append_incident(
                "stale_tmp_cleanup",
                f"Removed {len(removed_tmps)} stale .tmp file(s) from {eff_dir}",
                details={"files": removed_tmps[:25]},
            )
            actions.append(inc)

        health_after = self.check_health(
            data_dir=eff_dir,
            db_paths=db_paths,
            tool_forge=eff_forge,
            brain=eff_brain,
            bus=bus,
        )
        self._save_ledger()

        result = {
            "healed_count": len(actions),
            "actions": actions,
            "health_after": health_after,
        }
        if avoidance_rules:
            result["avoidance_rules"] = avoidance_rules
        self._emit_event("immune.healed", result, bus=bus)
        return result

    def get_status(self) -> dict[str, Any]:
        from core.synapses import immune_autopsy_synapse

        with self._lock:
            clusters = sorted(
                self._error_clusters.values(),
                key=lambda c: (int(c.get("count", 0)), str(c.get("last_seen", ""))),
                reverse=True,
            )
            return {
                "health_score": self._health_score,
                "status": self._status,
                "last_check": self._last_check,
                "total_healed": self._total_healed,
                "recent_incidents": list(reversed(self._incidents[-25:])),
                "error_clusters": clusters[:20],
                "isolated_paths": self.list_isolated_paths(active_only=True),
                "arena_failure_signatures_count": len(self._arena_failure_signatures),
                "autopsy_bridge": immune_autopsy_synapse.get_bridge_stats(),
                "running": bool(self._task is not None and not self._task.done()),
            }

    async def start(self) -> None:
        """Start periodic background health heartbeat loop."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()

        async def _loop() -> None:
            assert self._stop_event is not None
            while not self._stop_event.is_set():
                try:
                    report = await asyncio.to_thread(self.check_health)
                    if int(report.get("health_score", 100)) < 85:
                        await asyncio.to_thread(self.auto_heal)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("Immune background loop error: %s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    continue

        self._task = asyncio.create_task(_loop(), name="kiri-immune-heartbeat")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


def register_immune_tools(
    registry: ToolRegistry,
    immune: ImmuneSystem,
    *,
    autopsy_engine: Any = None,
) -> None:
    """Register `immune_status` and `immune_heal_now` on `registry` and wire quarantine->autopsy."""
    from core.synapses import immune_autopsy_synapse

    def _on_quarantine_bridge(verdict: dict[str, Any]) -> dict[str, Any]:
        target_engine = (
            autopsy_engine
            if autopsy_engine is not None
            else getattr(immune, "_autopsy_engine", None)
        )
        return immune_autopsy_synapse.on_quarantine_verdict(
            verdict, autopsy_engine=target_engine
        )

    immune.attach_quarantine_listener(_on_quarantine_bridge)

    async def _handle_immune_status(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        report = await asyncio.to_thread(immune.check_health, bus=getattr(ctx, "bus", None))
        status = immune.get_status()
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, **status, "check": report}, ensure_ascii=False),
        )

    async def _handle_immune_heal_now(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        bus = getattr(ctx, "bus", None)
        rel_key = str((_args or {}).get("release_isolation_key") or "").strip()
        released = immune.release_isolated_path(rel_key, bus=bus) if rel_key else False
        result = await asyncio.to_thread(immune.auto_heal, bus=bus)
        if rel_key:
            result["released_isolation"] = {"isolation_key": rel_key, "released": released}
        return ToolResult(ok=True, output=json.dumps({"ok": True, **result}, ensure_ascii=False))

    registry.register(
        ToolSpec(
            name="immune_status",
            description=(
                "Inspect Kiri's autonomous immune system health score, SQLite DB integrity, forged tool health, "
                "recurring fault clusters, and recent self-healed incidents."
            ),
            parameters={"type": "object", "properties": {}},
            handler=_handle_immune_status,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="immune_heal_now",
            description=(
                "Trigger Kiri's autonomous self-healing reflexes immediately: checkpoint bloated SQLite WALs, "
                "quarantine broken forged tools, clear expired provider cooldowns, and prune stale temp files."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "release_isolation_key": {
                        "type": "string",
                        "description": "Optional arena isolation key/code path to release during healing.",
                    }
                },
            },
            handler=_handle_immune_heal_now,
            tier=ToolTier.SAFE_WRITE,
            worker_allowed=True,
        )
    )
