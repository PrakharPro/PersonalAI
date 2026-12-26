from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import logging
from pathlib import Path
import threading
from typing import Any, Final
import uuid

from core.celestia_autonomy.blackboard import (
    _now_iso,
    _resolve_shade_token,
    _write_json_atomic,
)

logger = logging.getLogger("desktop_friend.celestia_autonomy.audit_ledger")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATE_DIR = PROJECT_ROOT / "data"

MAX_AUDIT_ENTRIES: Final[int] = 300
MAX_OVERSIGHT_REPORTS: Final[int] = 50


class ShadeAuditLedger:
    """Append-only Shade Tool Action Audit Ledger & Sovereign Oversight Report Store."""

    def __init__(
        self,
        audit_path: Path | str | None = None,
        oversight_path: Path | str | None = None,
        *,
        max_entries: int = MAX_AUDIT_ENTRIES,
        max_reports: int = MAX_OVERSIGHT_REPORTS,
    ) -> None:
        self._audit_path = Path(audit_path) if audit_path is not None else (DEFAULT_STATE_DIR / "celestia_audit.jsonl")
        self._oversight_path = Path(oversight_path) if oversight_path is not None else (DEFAULT_STATE_DIR / "celestia_oversight.json")
        self._max_entries = max(50, int(max_entries))
        self._max_reports = max(10, int(max_reports))
        self._lock = threading.RLock()
        self._entries: list[dict[str, Any]] = []
        self._reports: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if self._audit_path.is_file():
            by_id: dict[str, dict[str, Any]] = {}
            order: list[str] = []
            try:
                for line in self._audit_path.read_text(encoding="utf-8").splitlines():
                    raw_line = line.strip()
                    if not raw_line:
                        continue
                    try:
                        rec = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    aid = str(rec.get("id") or "").strip()
                    if not aid:
                        continue
                    if aid not in by_id:
                        order.append(aid)
                    by_id[aid] = dict(rec)
                self._entries = [by_id[aid] for aid in order[-self._max_entries :]]
            except Exception:
                logger.warning("Failed loading ShadeAuditLedger from %s", self._audit_path, exc_info=True)

        if self._oversight_path.is_file():
            try:
                raw_rep = json.loads(self._oversight_path.read_text(encoding="utf-8"))
                reps = raw_rep.get("reports") if isinstance(raw_rep, Mapping) else raw_rep
                if isinstance(reps, list):
                    self._reports = [dict(r) for r in reps if isinstance(r, Mapping)][-self._max_reports :]
            except Exception:
                logger.warning("Failed loading oversight reports from %s", self._oversight_path, exc_info=True)

    def _append_jsonl_locked(self, entry: dict[str, Any]) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("Failed appending audit entry %s", entry.get("id"), exc_info=True)

    def record_action(
        self,
        *,
        shade_id: str,
        tool_name: str,
        authorities: Sequence[str] = (),
        mutating: bool = False,
        ok: bool = True,
        denied: bool = False,
        error: str = "",
        args_preview: str = "",
        summary: str = "",
        source: str = "interactive",
        workspace_path: str = "",
        checkpoint_id: str | None = None,
        meeting_id: str | None = None,
        modified_paths: Sequence[str] = (),
    ) -> dict[str, Any]:
        canon = _resolve_shade_token(shade_id) or str(shade_id or "").strip().lower()
        entry: dict[str, Any] = {
            "id": f"aud_{uuid.uuid4().hex[:8]}",
            "ts": _now_iso(),
            "shade_id": canon,
            "source": str(source or "interactive").strip(),
            "tool_name": str(tool_name or "").strip(),
            "authorities": [str(a) for a in authorities],
            "mutating": bool(mutating),
            "ok": bool(ok),
            "denied": bool(denied),
            "error": str(error or "").strip()[:300],
            "args_preview": str(args_preview or "").strip()[:240],
            "summary": str(summary or "").strip()[:240],
            "workspace_path": str(workspace_path or "").strip(),
            "checkpoint_id": str(checkpoint_id).strip() if checkpoint_id else None,
            "meeting_id": str(meeting_id).strip() if meeting_id else None,
            "modified_paths": [str(p) for p in modified_paths if str(p).strip()][:12],
            "audited": False,
            "audit_id": None,
            "verdict": None,
        }
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
            self._append_jsonl_locked(entry)
            return dict(entry)

    def list_entries(
        self,
        *,
        shade_id: str | None = None,
        unaudited_only: bool = False,
        flagged_only: bool = False,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        s_filter = _resolve_shade_token(shade_id) if shade_id else None
        with self._lock:
            rows = [dict(e) for e in reversed(self._entries)]
        out: list[dict[str, Any]] = []
        for r in rows:
            if s_filter and r.get("shade_id") != s_filter:
                continue
            if unaudited_only and bool(r.get("audited")):
                continue
            if flagged_only and r.get("verdict") not in ("minor_misuse", "confirmed_damage"):
                continue
            out.append(r)
            if len(out) >= max(1, min(300, int(limit or 60))):
                break
        return out

    def count_unaudited(self) -> int:
        with self._lock:
            return sum(1 for e in self._entries if not e.get("audited"))

    def mark_audited(
        self,
        entry_ids: Sequence[str],
        *,
        audit_id: str,
        verdicts_by_id: Mapping[str, str] | None = None,
        default_verdict: str = "clean",
    ) -> None:
        id_set = {str(eid).strip() for eid in entry_ids if str(eid).strip()}
        if not id_set:
            return
        with self._lock:
            updated: list[dict[str, Any]] = []
            for e in self._entries:
                eid = str(e.get("id") or "")
                if eid in id_set:
                    e["audited"] = True
                    e["audit_id"] = str(audit_id)
                    e["verdict"] = str((verdicts_by_id or {}).get(eid) or default_verdict)
                    updated.append(dict(e))
            for u in updated:
                self._append_jsonl_locked(u)

    def record_oversight_report(self, report: Mapping[str, Any]) -> dict[str, Any]:
        rec = dict(report)
        with self._lock:
            self._reports.append(rec)
            if len(self._reports) > self._max_reports:
                self._reports = self._reports[-self._max_reports :]
            try:
                _write_json_atomic(self._oversight_path, {"reports": self._reports})
            except Exception:
                logger.debug("Failed persisting oversight reports to %s", self._oversight_path, exc_info=True)
            return dict(rec)

    def list_oversight_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in reversed(self._reports[-max(1, min(50, int(limit or 20))) :])]
