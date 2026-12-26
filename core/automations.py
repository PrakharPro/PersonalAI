from __future__ import annotations

import asyncio
import calendar
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
import fnmatch
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_VALID_TRIGGER_TYPES: frozenset[str] = frozenset(
    {"cron", "file_created", "app_event", "system_threshold", "manual"}
)
_SKILL_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _normalize_skill_slug_for_shortcut(raw: Any) -> str:
    return _SKILL_SLUG_RE.sub("-", str(raw or "").strip().lower()).strip("-_")[:60]


def _dedupe_str_list(items: Iterable[str] | None, *, limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or ():
        s = str(raw or "").strip()
        low = s.lower()
        if not s or low in seen:
            continue
        seen.add(low)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def upsert_proactive_automation_record(
    memory: Any,
    *,
    name: str,
    trigger_type: str,
    trigger_config: Mapping[str, Any] | None = None,
    action_prompt: str,
    dedupe_signature: str = "",
    source: str = "steward",
    enabled: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Idempotently validate and create or update a proactive automation suggested by Steward.

    Returns `(automation_record, created)`.
    """
    clean_name = str(name or "").strip()[:120]
    if not clean_name:
        raise ValueError("name must be a non-empty string.")
    clean_trigger = str(trigger_type or "").strip()
    if clean_trigger not in _VALID_TRIGGER_TYPES:
        allowed = ", ".join(sorted(_VALID_TRIGGER_TYPES))
        raise ValueError(f"Invalid trigger_type (expected one of: {allowed}).")
    clean_prompt = str(action_prompt or "").strip()
    if not clean_prompt:
        raise ValueError("action_prompt must be a non-empty string.")

    cfg: dict[str, Any] = dict(trigger_config or {})
    if clean_trigger == "cron":
        ok_cron, cron_err = validate_cron_expr(cfg.get("expr"))
        if not ok_cron:
            raise ValueError(cron_err)
        cfg["expr"] = str(cfg["expr"]).strip()
    elif clean_trigger == "app_event":
        pat = cfg.get("pattern")
        if not isinstance(pat, str) or not pat.strip():
            raise ValueError("app_event requires a non-empty trigger_config.pattern.")
        cfg["pattern"] = pat.strip()
    elif clean_trigger == "file_created":
        pat = cfg.get("pattern")
        watch_path = cfg.get("path")
        if not ((isinstance(pat, str) and pat.strip()) or (isinstance(watch_path, str) and watch_path.strip())):
            raise ValueError("file_created requires trigger_config.pattern or trigger_config.path.")
        if isinstance(pat, str):
            cfg["pattern"] = pat.strip()
        if isinstance(watch_path, str):
            cfg["path"] = watch_path.strip()
    elif clean_trigger == "system_threshold":
        pat = cfg.get("pattern")
        if pat is not None and not isinstance(pat, str):
            raise ValueError("system_threshold trigger_config.pattern must be a string or null.")
        if isinstance(pat, str):
            cfg["pattern"] = pat.strip()
    elif clean_trigger == "manual":
        raw_slug = cfg.get("skill_slug")
        if raw_slug is not None:
            if not isinstance(raw_slug, str) or not _normalize_skill_slug_for_shortcut(raw_slug):
                raise ValueError("manual trigger_config.skill_slug must be a non-empty valid slug.")
            cfg["skill_slug"] = _normalize_skill_slug_for_shortcut(raw_slug)

    clean_source = str(source or "steward").strip()[:40]
    clean_sig = str(dedupe_signature or "").strip()[:160]
    cfg["source"] = clean_source
    if clean_sig:
        cfg["steward_signature"] = clean_sig

    existing_items = memory.list_automations(enabled_only=False)
    sig_match: Mapping[str, Any] | None = None
    name_match: Mapping[str, Any] | None = None
    for item in existing_items or ():
        if not isinstance(item, Mapping):
            continue
        item_cfg = item.get("trigger_config")
        if (
            clean_sig
            and isinstance(item_cfg, Mapping)
            and str(item_cfg.get("steward_signature") or "").strip() == clean_sig
        ):
            sig_match = item
            break
        if (
            name_match is None
            and str(item.get("trigger_type") or "").strip() == clean_trigger
            and str(item.get("name") or "").strip().lower() == clean_name.lower()
        ):
            name_match = item

    target = sig_match or name_match
    if target is not None:
        aid = _parse_automation_id(target.get("id"))
        if aid is not None and hasattr(memory, "update_automation"):
            updated = memory.update_automation(
                aid,
                name=clean_name,
                trigger_type=clean_trigger,
                trigger_config=cfg,
                action_prompt=clean_prompt,
                enabled=bool(enabled),
            )
            if isinstance(updated, Mapping):
                return dict(updated), False

    created = memory.create_automation(
        name=clean_name,
        trigger_type=clean_trigger,
        trigger_config=cfg,
        action_prompt=clean_prompt,
        enabled=bool(enabled),
    )
    return dict(created), True


def upsert_skill_shortcut_record(
    memory: Any,
    skill_slug: str,
    *,
    name: str,
    action_prompt: str,
    description: str = "",
    triggers: Iterable[str] = (),
    params: Iterable[str] = (),
    shortcut_label: str = "",
    playbook_signature: str = "",
    enabled: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Idempotently create or update a `manual` 1-click skill shortcut automation in `memory`.

    Returns `(automation_record, created)`.
    """
    clean_slug = _normalize_skill_slug_for_shortcut(skill_slug)
    if not clean_slug:
        raise ValueError("skill_slug must be a non-empty valid slug.")
    clean_name = str(name or "").strip()[:120]
    if not clean_name:
        raise ValueError("name must be a non-empty string.")
    clean_prompt = str(action_prompt or "").strip()
    if not clean_prompt:
        raise ValueError("action_prompt must be a non-empty string.")

    triggers_list = _dedupe_str_list(triggers, limit=8)
    params_list = _dedupe_str_list(params, limit=12)
    clean_desc = str(description or "").strip()[:240]
    clean_label = str(shortcut_label or clean_name).strip()[:80]
    clean_sig = str(playbook_signature or "").strip()[:160]

    trigger_config: dict[str, Any] = {
        "skill_slug": clean_slug,
        "shortcut_label": clean_label,
        "one_click": True,
        "description": clean_desc,
        "triggers": triggers_list,
        "params": params_list,
    }
    if clean_sig:
        trigger_config["playbook_signature"] = clean_sig

    existing_items = memory.list_automations(enabled_only=False)
    matched: Mapping[str, Any] | None = None
    sig_match: Mapping[str, Any] | None = None
    for item in existing_items or ():
        if not isinstance(item, Mapping) or item.get("trigger_type") != "manual":
            continue
        cfg = item.get("trigger_config")
        if not isinstance(cfg, Mapping):
            continue
        if str(cfg.get("skill_slug") or "").strip().lower() == clean_slug:
            matched = item
            break
        if clean_sig and sig_match is None and str(cfg.get("playbook_signature") or "").strip() == clean_sig:
            sig_match = item

    target = matched or sig_match
    if target is not None:
        aid = _parse_automation_id(target.get("id"))
        if aid is not None and hasattr(memory, "update_automation"):
            updated = memory.update_automation(
                aid,
                name=clean_name,
                trigger_type="manual",
                trigger_config=trigger_config,
                action_prompt=clean_prompt,
                enabled=bool(enabled),
            )
            if isinstance(updated, Mapping):
                return dict(updated), False

    created = memory.create_automation(
        name=clean_name,
        trigger_type="manual",
        trigger_config=trigger_config,
        action_prompt=clean_prompt,
        enabled=bool(enabled),
    )
    return dict(created), True
_DIGITS_RE = re.compile(r"^\d+$")
_GLOB_META_RE = re.compile(r"[*?[]")


def _parse_automation_id(raw: Any) -> int | None:
    """Safely parse a positive integer automation ID, rejecting booleans and malformed values."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            val = int(raw)
            return val if val > 0 else None
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if _DIGITS_RE.fullmatch(text):
            val = int(text)
            return val if val > 0 else None
        return None
    return None


def _parse_cron_part(part: str, min_val: int, max_val: int) -> tuple[int, int, int] | None:
    """Parse one comma-separated cron token into (lo, hi, step), or None if invalid."""
    token = part.strip()
    if not token:
        return None
    step = 1
    has_step = "/" in token
    if has_step:
        base, step_s = token.split("/", 1)
        if not _DIGITS_RE.fullmatch(step_s.strip()):
            return None
        step = int(step_s.strip())
        if step <= 0:
            return None
    else:
        base = token
    base = base.strip()
    if base == "*":
        return (min_val, max_val, step)
    if "-" in base:
        lo_s, hi_s = base.split("-", 1)
        lo_s, hi_s = lo_s.strip(), hi_s.strip()
        if not (_DIGITS_RE.fullmatch(lo_s) and _DIGITS_RE.fullmatch(hi_s)):
            return None
        lo, hi = int(lo_s), int(hi_s)
        if lo < min_val or hi > max_val or lo > hi:
            return None
        return (lo, hi, step)
    if has_step:
        return None
    if not _DIGITS_RE.fullmatch(base):
        return None
    exact = int(base)
    if exact < min_val or exact > max_val:
        return None
    return (exact, exact, 1)


def _expand_cron_field(field_expr: str, min_val: int, max_val: int) -> set[int] | None:
    expr = str(field_expr or "").strip()
    if not expr:
        return None
    values: set[int] = set()
    for part in expr.split(","):
        parsed = _parse_cron_part(part, min_val, max_val)
        if parsed is None:
            return None
        lo, hi, step = parsed
        values.update(range(lo, hi + 1, step))
    return values if values else None


def _validate_cron_field(field_expr: str, min_val: int, max_val: int) -> bool:
    return _expand_cron_field(field_expr, min_val, max_val) is not None


def validate_cron_expr(expr: Any) -> tuple[bool, str]:
    """Validate a standard 5-field cron expression ('min hour dom month dow')."""
    if not isinstance(expr, str) or not expr.strip():
        return False, "cron trigger_config.expr must be a non-empty 5-field cron string."
    parts = expr.strip().split()
    if len(parts) != 5:
        return False, f"Invalid cron expression (expected 5 fields): {expr!r}"
    bounds = (
        ("minute", 0, 59),
        ("hour", 0, 23),
        ("day-of-month", 1, 31),
        ("month", 1, 12),
        ("day-of-week", 0, 7),
    )
    for field_val, (label, lo, hi) in zip(parts, bounds):
        if not _validate_cron_field(field_val, lo, hi):
            return False, f"Invalid cron {label} field: {field_val!r}"
    return True, ""


def _match_cron_field(field_expr: str, value: int, min_val: int, max_val: int) -> bool:
    expanded = _expand_cron_field(field_expr, min_val, max_val)
    return expanded is not None and value in expanded


def cron_matches(expr: str, dt: datetime) -> bool:
    """Return True if a standard 5-field cron expression ('min hour dom month dow') matches `dt`."""
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        return False
    minute_f, hour_f, dom_f, month_f, dow_f = parts
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _match_cron_field(minute_f, dt.minute, 0, 59)
        and _match_cron_field(hour_f, dt.hour, 0, 23)
        and _match_cron_field(dom_f, dt.day, 1, 31)
        and _match_cron_field(month_f, dt.month, 1, 12)
        and (_match_cron_field(dow_f, cron_dow, 0, 7) or (cron_dow == 0 and _match_cron_field(dow_f, 7, 0, 7)))
    )


def next_cron_datetime(expr: str, after_dt: datetime) -> datetime | None:
    """Compute the exact next wall-clock datetime strictly after `after_dt`'s minute matching `expr` via field jumping."""
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        return None
    mins = _expand_cron_field(parts[0], 0, 59)
    hours = _expand_cron_field(parts[1], 0, 23)
    doms = _expand_cron_field(parts[2], 1, 31)
    months = _expand_cron_field(parts[3], 1, 12)
    raw_dows = _expand_cron_field(parts[4], 0, 7)
    if not (mins and hours and doms and months and raw_dows):
        return None
    dows = {(0 if d == 7 else d) for d in raw_dows}

    cand = after_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_year = cand.year + 5
    sorted_months = sorted(months)
    sorted_hours = sorted(hours)
    sorted_mins = sorted(mins)

    while cand.year <= max_year:
        if cand.month not in months:
            next_m = next((m for m in sorted_months if m > cand.month), None)
            if next_m is None:
                cand = cand.replace(year=cand.year + 1, month=sorted_months[0], day=1, hour=0, minute=0)
            else:
                cand = cand.replace(month=next_m, day=1, hour=0, minute=0)
            continue

        max_day = calendar.monthrange(cand.year, cand.month)[1]
        cron_dow = (cand.weekday() + 1) % 7
        if cand.day > max_day or cand.day not in doms or cron_dow not in dows:
            cand = (cand.replace(hour=0, minute=0) + timedelta(days=1))
            continue

        if cand.hour not in hours:
            next_h = next((h for h in sorted_hours if h > cand.hour), None)
            if next_h is None:
                cand = (cand.replace(hour=0, minute=0) + timedelta(days=1))
            else:
                cand = cand.replace(hour=next_h, minute=0)
            continue

        if cand.minute not in mins:
            next_min = next((m for m in sorted_mins if m > cand.minute), None)
            if next_min is None:
                if cand.hour == 23:
                    cand = (cand.replace(hour=0, minute=0) + timedelta(days=1))
                else:
                    cand = cand.replace(hour=cand.hour + 1, minute=0)
            else:
                cand = cand.replace(minute=next_min)
            continue

        return cand
    return None


def _resolve_file_watch_spec(cfg: Mapping[str, Any]) -> tuple[Path, str] | None:
    """Resolve `(watch_dir, filename_glob)` from `trigger_config` (`path` + `pattern` or combined path-glob `pattern`)."""
    raw_dir = str(cfg.get("path") or cfg.get("dir") or cfg.get("directory") or "").strip()
    raw_pat = str(cfg.get("pattern") or "*").strip()
    if raw_dir:
        watch_dir = Path(os.path.expanduser(raw_dir)).resolve()
        glob_pat = raw_pat or "*"
        return watch_dir, glob_pat
    if not raw_pat:
        return None
    expanded = os.path.expanduser(raw_pat)
    p = Path(expanded)
    if _GLOB_META_RE.search(p.name) and not _GLOB_META_RE.search(str(p.parent)):
        base_parent = p.parent if str(p.parent) not in ("", ".") else Path.cwd()
        return base_parent.resolve(), p.name
    if p.is_dir():
        return p.resolve(), "*"
    return Path.cwd().resolve(), raw_pat


class AutomationEngine:
    """Zero-polling cron, file-watch, app-event, and system-threshold automation engine running on isolated worker lanes."""

    def __init__(
        self,
        *,
        memory: Any,
        bus: Any = None,
        worker: Any = None,
        state: Any = None,
        tick_interval_s: float = 60.0,
        file_poll_interval_s: float = 2.5,
    ) -> None:
        self._memory = memory
        self._bus = bus
        self._worker = worker
        self._state = state
        self._tick_interval_s = max(1.0, float(tick_interval_s))
        self._file_poll_interval_s = max(0.5, float(file_poll_interval_s))
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._file_task: asyncio.Task[None] | None = None
        self._unsubs: list[Any] = []
        self._last_minute_key: str = ""
        self._cooldown_until: dict[int, float] = {}
        self._seen_files: dict[int, set[str]] = {}
        self._uia_som_rescue_hook: Any = None

    def wake(self) -> None:
        """Wake cron and file-watcher loops immediately after automation CRUD changes."""
        self._wake_event.set()

    def _resolve_worker(self) -> Any:
        if self._worker is not None:
            return self._worker
        if self._state is not None:
            return getattr(self._state, "worker", None)
        return None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._cron_loop(), name="kiri_automation_cron")
        self._file_task = asyncio.create_task(self._file_watch_loop(), name="kiri_automation_file_watch")
        if self._bus is not None and hasattr(self._bus, "subscribe"):
            self._unsubs.append(
                self._bus.subscribe(
                    "sense.window.changed",
                    self._on_app_event,
                    priority=Priority.LOW,
                    name="automations.app_event",
                )
            )
            for sys_topic in (
                "sense.system.alert",
                "sense.system.high_load",
                "sense.power.low_battery",
                "sense.power.ac_changed",
                "sense.vitals.*",
            ):
                self._unsubs.append(
                    self._bus.subscribe(
                        sys_topic,
                        self._on_system_event,
                        priority=Priority.LOW,
                        name=f"automations.sys:{sys_topic}",
                    )
                )
            self._unsubs.append(
                self._bus.subscribe(
                    "worker.job.finished",
                    self._on_worker_job_finished,
                    priority=Priority.LOW,
                    name="automations.worker_finished",
                )
            )
        try:
            from core.synapses import win32_window_automations_synapse

            self._uia_som_rescue_hook = win32_window_automations_synapse.register_ui_a_som_rescue_hook(self)
        except Exception:
            logger.debug("Failed registering UIA SoM rescue hook", exc_info=True)

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        if self._uia_som_rescue_hook is not None and hasattr(self._uia_som_rescue_hook, "detach"):
            try:
                self._uia_som_rescue_hook.detach()
            except Exception:
                pass
            self._uia_som_rescue_hook = None
        for t in (self._task, self._file_task):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._file_task = None

    def _check_and_arm_cooldown(self, aid: int, cooldown_s: float) -> bool:
        now_m = time.monotonic()
        until = self._cooldown_until.get(aid, 0.0)
        if now_m < until:
            return False
        if cooldown_s > 0.0:
            self._cooldown_until[aid] = now_m + cooldown_s
        return True

    async def _compute_next_cron_sleep_s(self, now: datetime) -> float:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return self._tick_interval_s
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        earliest: datetime | None = None
        for a in autos:
            if not isinstance(a, Mapping) or a.get("trigger_type") != "cron":
                continue
            cfg = a.get("trigger_config")
            if not isinstance(cfg, Mapping):
                continue
            expr = str(cfg.get("expr") or "").strip()
            if not expr:
                continue
            nxt = next_cron_datetime(expr, now)
            if nxt is not None and (earliest is None or nxt < earliest):
                earliest = nxt
        if earliest is None:
            return 300.0
        delta = (earliest - datetime.now()).total_seconds()
        return max(0.5, min(3600.0, delta))

    async def _cron_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            sleep_s = self._tick_interval_s
            try:
                now = datetime.now()
                mkey = now.strftime("%Y-%m-%d %H:%M")
                if mkey != self._last_minute_key:
                    self._last_minute_key = mkey
                    await self.evaluate_cron(now)
                sleep_s = await self._compute_next_cron_sleep_s(datetime.now())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Automation cron tick error", exc_info=True)
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_s)
            except TimeoutError:
                pass

    async def _file_watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self._memory is None or not hasattr(self._memory, "list_automations"):
                    await asyncio.sleep(30.0)
                    continue
                autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
                file_autos = [
                    a for a in autos
                    if isinstance(a, Mapping) and a.get("trigger_type") == "file_created"
                ]
                active_aids = {
                    aid for a in file_autos if (aid := _parse_automation_id(a.get("id"))) is not None
                }
                for stale_id in list(self._seen_files.keys()):
                    if stale_id not in active_aids:
                        self._seen_files.pop(stale_id, None)

                if not file_autos:
                    await asyncio.sleep(10.0)
                    continue

                for a in file_autos:
                    aid = _parse_automation_id(a.get("id"))
                    cfg = a.get("trigger_config")
                    if aid is None or not isinstance(cfg, Mapping):
                        continue
                    spec = _resolve_file_watch_spec(cfg)
                    if spec is None:
                        continue
                    watch_dir, glob_pat = spec
                    if not watch_dir.is_dir():
                        continue
                    try:
                        entries = await asyncio.to_thread(
                            lambda d=watch_dir, g=glob_pat: {
                                str(entry.path)
                                for entry in os.scandir(d)
                                if entry.is_file() and fnmatch.fnmatch(entry.name, g)
                            }
                        )
                    except OSError:
                        continue
                    if aid not in self._seen_files:
                        # Baseline initial files so existing files on boot do not mass-fire.
                        self._seen_files[aid] = entries
                        continue
                    known = self._seen_files[aid]
                    created = sorted(entries - known)
                    self._seen_files[aid] = entries
                    if created:
                        cd_s = max(0.0, float(cfg.get("cooldown_s", 5.0) or 0.0))
                        if self._check_and_arm_cooldown(aid, cd_s):
                            await self.run_now(
                                aid,
                                trigger_context={"trigger": "file_created", "files": created[:10]},
                            )
                await asyncio.sleep(self._file_poll_interval_s)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Automation file watcher error", exc_info=True)
                await asyncio.sleep(5.0)

    async def evaluate_cron(self, now: datetime) -> list[int]:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return []
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        fired: list[int] = []
        for a in autos:
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "cron":
                    continue
                cfg = a.get("trigger_config")
                if not isinstance(cfg, Mapping):
                    continue
                expr = str(cfg.get("expr") or "")
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue
                if expr and cron_matches(expr, now):
                    await self.run_now(aid, trigger_context={"trigger": "cron", "expr": expr})
                    fired.append(aid)
            except Exception:
                logger.warning("Automation cron evaluation failed for entry %r", a, exc_info=True)
        return fired

    async def _on_app_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        proc = str((event.payload or {}).get("process") or "").lower()
        title = str((event.payload or {}).get("title") or "").lower()
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "app_event":
                    continue
                cfg = a.get("trigger_config")
                if not isinstance(cfg, Mapping):
                    continue
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue
                pat = str(cfg.get("pattern") or "").strip().lower()
                if pat and (pat in proc or pat in title):
                    cd_s = max(0.0, float(cfg.get("cooldown_s", 60.0) if cfg.get("cooldown_s") is not None else 60.0))
                    if self._check_and_arm_cooldown(aid, cd_s):
                        await self.run_now(
                            aid,
                            trigger_context={"trigger": "app_event", "process": proc, "title": title[:140]},
                        )
            except Exception:
                logger.warning("Automation app_event evaluation failed for entry %r", a, exc_info=True)
        if self._uia_som_rescue_hook is not None and hasattr(self._uia_som_rescue_hook, "handle_window_event"):
            try:
                await self._uia_som_rescue_hook.handle_window_event(event)
            except Exception:
                logger.debug("UIA SoM rescue window event handling failed", exc_info=True)

    async def _on_system_event(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "list_automations"):
            return
        p = event.payload if isinstance(event.payload, Mapping) else {}
        haystack = " ".join(
            str(x).lower()
            for x in (event.topic, p.get("kind", ""), p.get("reason", ""))
            if x
        )
        # For periodic passive `sense.vitals.updated`, only match if an explicit numeric threshold or pattern matches
        is_passive_vitals = event.topic.startswith("sense.vitals.")
        autos = await asyncio.to_thread(self._memory.list_automations, enabled_only=True)
        for a in autos:
            try:
                if not isinstance(a, Mapping) or a.get("trigger_type") != "system_threshold":
                    continue
                cfg = a.get("trigger_config")
                if cfg is not None and not isinstance(cfg, Mapping):
                    continue
                cfg_map = cfg or {}
                aid = _parse_automation_id(a.get("id"))
                if aid is None:
                    continue

                pat = str(cfg_map.get("pattern") or "").strip().lower()
                cpu_thresh = cfg_map.get("cpu_percent")
                ram_thresh = cfg_map.get("ram_percent")
                bat_thresh = cfg_map.get("battery_percent")

                matched = False
                if cpu_thresh is not None and isinstance(p.get("cpu_percent"), (int, float)):
                    if float(p["cpu_percent"]) >= float(cpu_thresh):
                        matched = True
                if ram_thresh is not None and isinstance(p.get("ram_percent"), (int, float)):
                    if float(p["ram_percent"]) >= float(ram_thresh):
                        matched = True
                if bat_thresh is not None and isinstance(p.get("battery_percent"), (int, float)):
                    if float(p["battery_percent"]) <= float(bat_thresh):
                        matched = True
                if not is_passive_vitals and not (cpu_thresh or ram_thresh or bat_thresh):
                    if not pat or pat in haystack:
                        matched = True
                elif pat and pat in haystack and not is_passive_vitals:
                    matched = True

                if matched:
                    cd_s = max(0.0, float(cfg_map.get("cooldown_s", 300.0) if cfg_map.get("cooldown_s") is not None else 300.0))
                    if self._check_and_arm_cooldown(aid, cd_s):
                        await self.run_now(
                            aid,
                            trigger_context={"trigger": event.topic, "payload": dict(p)},
                        )
            except Exception:
                logger.warning("Automation system_threshold evaluation failed for entry %r", a, exc_info=True)
        if not is_passive_vitals and self._uia_som_rescue_hook is not None and hasattr(self._uia_som_rescue_hook, "handle_window_event"):
            try:
                await self._uia_som_rescue_hook.handle_window_event(event)
            except Exception:
                logger.debug("UIA SoM rescue system event handling failed", exc_info=True)

    async def _on_worker_job_finished(self, event: Event) -> None:
        if self._memory is None or not hasattr(self._memory, "record_automation_run"):
            return
        p = event.payload if isinstance(event.payload, Mapping) else {}
        aid = _parse_automation_id(p.get("automation_id"))
        if aid is None:
            return
        status = str(p.get("status") or "completed").strip().lower()
        out = str(p.get("result_markdown") or p.get("result_summary") or p.get("error") or status).strip()
        try:
            await asyncio.to_thread(self._memory.record_automation_run, aid, status=status, output=out[:8000])
        except Exception:
            logger.debug("Failed recording completed automation #%d output", aid, exc_info=True)
        if self._bus is not None and hasattr(self._bus, "emit_nowait"):
            self._bus.emit_nowait(
                Event(
                    topic="automation.run.finished",
                    payload={
                        "automation_id": aid,
                        "job_id": p.get("job_id"),
                        "status": status,
                        "output": out[:4000],
                        "thread_id": f"auto_{aid}",
                    },
                    source="automations",
                    priority=Priority.NORMAL,
                )
            )

    async def run_now(
        self,
        automation_id: int,
        *,
        trigger_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an automation on its own isolated `auto_<id>` background lane (NEVER spoofing user chat)."""
        if self._memory is None or not hasattr(self._memory, "get_automation"):
            return {"ok": False, "error": "Memory store unavailable"}
        aid = _parse_automation_id(automation_id)
        if aid is None:
            return {"ok": False, "error": "Invalid automation_id."}
        auto = await asyncio.to_thread(self._memory.get_automation, aid)
        if auto is None:
            return {"ok": False, "error": f"Automation #{aid} not found"}

        prompt = str(auto.get("action_prompt") or "").strip()
        auto_thread_id = f"auto_{aid}"
        ctx_suffix = f"\nTrigger Context: {json.dumps(dict(trigger_context), ensure_ascii=False)}" if trigger_context else ""
        full_prompt = f"[Automation #{aid}: {auto['name']}]\n{prompt}{ctx_suffix}".strip()

        job_id: int | None = None
        if prompt and hasattr(self._memory, "enqueue_job"):
            job = await asyncio.to_thread(
                self._memory.enqueue_job,
                "agent_task",
                payload={
                    "title": f"Automation: {auto['name']}",
                    "prompt": full_prompt,
                    "thread_id": auto_thread_id,
                    "automation_id": aid,
                },
                priority="now",
            )
            if isinstance(job, Mapping) and job.get("id") is not None:
                job_id = int(job["id"])
            worker = self._resolve_worker()
            if worker is not None and hasattr(worker, "wake"):
                worker.wake()

        if self._bus is not None and hasattr(self._bus, "publish"):
            await self._bus.publish(
                Event(
                    topic="automation.run.started",
                    payload={
                        "automation_id": aid,
                        "name": auto["name"],
                        "thread_id": auto_thread_id,
                        "job_id": job_id,
                    },
                    source="automations",
                    priority=Priority.NORMAL,
                )
            )
        status_note = f"Queued background job #{job_id} on {auto_thread_id}" if job_id is not None else "Triggered"
        await asyncio.to_thread(self._memory.record_automation_run, aid, status="running" if job_id else "triggered", output=status_note)
        return {"ok": True, "id": aid, "name": auto["name"], "thread_id": auto_thread_id, "job_id": job_id}

    async def upsert_skill_shortcut(
        self,
        skill_slug: str,
        *,
        name: str,
        action_prompt: str,
        description: str = "",
        triggers: Iterable[str] = (),
        params: Iterable[str] = (),
        shortcut_label: str = "",
        playbook_signature: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Idempotently register or update an on-demand `manual` 1-click skill shortcut (0.00% idle CPU)."""
        if self._memory is None or not (
            hasattr(self._memory, "list_automations") and hasattr(self._memory, "create_automation")
        ):
            return {"ok": False, "error": "Memory store unavailable"}
        clean_slug = _normalize_skill_slug_for_shortcut(skill_slug)
        try:
            item, created = await asyncio.to_thread(
                upsert_skill_shortcut_record,
                self._memory,
                skill_slug,
                name=name,
                action_prompt=action_prompt,
                description=description,
                triggers=triggers,
                params=params,
                shortcut_label=shortcut_label,
                playbook_signature=playbook_signature,
                enabled=enabled,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        aid = _parse_automation_id(item.get("id"))
        cfg = item.get("trigger_config") if isinstance(item.get("trigger_config"), Mapping) else {}
        ev = Event(
            topic="automation.shortcut.registered",
            payload={
                "automation_id": aid,
                "skill_slug": clean_slug,
                "name": item.get("name", name),
                "shortcut_label": cfg.get("shortcut_label", shortcut_label or name),
                "created": created,
                "triggers": list(cfg.get("triggers") or []),
                "params": list(cfg.get("params") or []),
            },
            source="automations",
            priority=Priority.NORMAL,
        )
        if self._bus is not None:
            if hasattr(self._bus, "publish"):
                await self._bus.publish(ev)
            elif hasattr(self._bus, "emit_nowait"):
                self._bus.emit_nowait(ev)

        return {
            "ok": True,
            "created": created,
            "automation_id": aid,
            "skill_slug": clean_slug,
            "automation": item,
        }

    async def upsert_proactive_automation(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_config: Mapping[str, Any] | None = None,
        action_prompt: str,
        dedupe_signature: str = "",
        source: str = "steward",
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Idempotently register or update a Steward-suggested proactive automation and wake engine loops."""
        if self._memory is None or not (
            hasattr(self._memory, "list_automations") and hasattr(self._memory, "create_automation")
        ):
            return {"ok": False, "error": "Memory store unavailable"}
        try:
            item, created = await asyncio.to_thread(
                upsert_proactive_automation_record,
                self._memory,
                name=name,
                trigger_type=trigger_type,
                trigger_config=trigger_config,
                action_prompt=action_prompt,
                dedupe_signature=dedupe_signature,
                source=source,
                enabled=enabled,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        self.wake()
        aid = _parse_automation_id(item.get("id"))
        ev = Event(
            topic="automation.proactive.registered",
            payload={
                "automation_id": aid,
                "name": item.get("name", name),
                "trigger_type": item.get("trigger_type", trigger_type),
                "source": str(source or "steward").strip()[:40],
                "dedupe_signature": str(dedupe_signature or "").strip()[:160],
                "created": created,
            },
            source="automations",
            priority=Priority.NORMAL,
        )
        if self._bus is not None:
            if hasattr(self._bus, "publish"):
                await self._bus.publish(ev)
            elif hasattr(self._bus, "emit_nowait"):
                self._bus.emit_nowait(ev)

        return {
            "ok": True,
            "created": created,
            "automation_id": aid,
            "automation": item,
        }


async def _handle_automation_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "create_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")

    raw_name = args.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "name must be a non-empty string."}), summary="invalid name")
    name = raw_name.strip()

    raw_trigger = args.get("trigger_type")
    if not isinstance(raw_trigger, str) or raw_trigger.strip() not in _VALID_TRIGGER_TYPES:
        allowed = ", ".join(sorted(_VALID_TRIGGER_TYPES))
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid trigger_type (expected one of: {allowed})."}),
            summary="invalid trigger_type",
        )
    trigger_type = raw_trigger.strip()

    raw_prompt = args.get("action_prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "action_prompt must be a non-empty string."}), summary="empty action_prompt")
    action_prompt = raw_prompt.strip()

    raw_cfg = args.get("trigger_config")
    if raw_cfg is None:
        trigger_config: dict[str, Any] = {}
    elif isinstance(raw_cfg, dict):
        trigger_config = dict(raw_cfg)
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "trigger_config must be an object."}), summary="invalid trigger_config")

    if trigger_type == "cron":
        ok_cron, cron_err = validate_cron_expr(trigger_config.get("expr"))
        if not ok_cron:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": cron_err}), summary="invalid cron")
        trigger_config["expr"] = str(trigger_config["expr"]).strip()
    elif trigger_type == "app_event":
        pat = trigger_config.get("pattern")
        if not isinstance(pat, str) or not pat.strip():
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "app_event requires a non-empty trigger_config.pattern."}),
                summary="invalid pattern",
            )
        trigger_config["pattern"] = pat.strip()
    elif trigger_type == "file_created":
        pat = trigger_config.get("pattern")
        watch_path = trigger_config.get("path")
        if not ((isinstance(pat, str) and pat.strip()) or (isinstance(watch_path, str) and watch_path.strip())):
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "file_created requires trigger_config.pattern or trigger_config.path."}),
                summary="invalid file_created config",
            )
        if isinstance(pat, str):
            trigger_config["pattern"] = pat.strip()
        if isinstance(watch_path, str):
            trigger_config["path"] = watch_path.strip()
    elif trigger_type == "system_threshold":
        pat = trigger_config.get("pattern")
        if pat is not None and not isinstance(pat, str):
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "system_threshold trigger_config.pattern must be a string or null."}),
                summary="invalid pattern",
            )
        if isinstance(pat, str):
            trigger_config["pattern"] = pat.strip()
    elif trigger_type == "manual":
        raw_slug = trigger_config.get("skill_slug")
        if raw_slug is not None:
            if not isinstance(raw_slug, str) or not _normalize_skill_slug_for_shortcut(raw_slug):
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": "manual trigger_config.skill_slug must be a non-empty valid slug."}),
                    summary="invalid skill_slug",
                )
            trigger_config["skill_slug"] = _normalize_skill_slug_for_shortcut(raw_slug)
        for list_key in ("triggers", "params"):
            val = trigger_config.get(list_key)
            if val is not None and not isinstance(val, list):
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"manual trigger_config.{list_key} must be a list."}),
                    summary=f"invalid {list_key}",
                )

    raw_enabled = args.get("enabled")
    if raw_enabled is None:
        enabled = True
    elif isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "enabled must be a boolean."}), summary="invalid enabled")

    item = await asyncio.to_thread(
        ctx.memory.create_automation,
        name=name,
        trigger_type=trigger_type,
        trigger_config=trigger_config,
        action_prompt=action_prompt,
        enabled=enabled,
    )
    eng = getattr(ctx, "automation_engine", None)
    if eng is not None and hasattr(eng, "wake"):
        eng.wake()
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": item}, ensure_ascii=False), summary=f"created automation #{item['id']}")


async def _handle_automation_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "list_automations"):
        return ToolResult(ok=True, output=json.dumps({"ok": True, "automations": []}), summary="0 automations")
    items = await asyncio.to_thread(ctx.memory.list_automations)
    return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "automations": items}, ensure_ascii=False), summary=f"{len(items)} automation(s)")


async def _handle_automation_toggle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "update_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
    raw_enabled = args.get("enabled")
    if raw_enabled is None:
        enabled = True
    elif isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "enabled must be a boolean."}), summary="invalid enabled")
    updated = await asyncio.to_thread(ctx.memory.update_automation, aid, enabled=enabled)
    if updated is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Automation #{aid} not found"}), summary="not found")
    eng = getattr(ctx, "automation_engine", None)
    if eng is not None and hasattr(eng, "wake"):
        eng.wake()
    return ToolResult(ok=True, output=json.dumps({"ok": True, "automation": updated}, ensure_ascii=False), summary=f"automation #{aid} enabled={enabled}")


async def _handle_automation_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None or not hasattr(ctx.memory, "delete_automation"):
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Memory unavailable"}), summary="no memory")
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
    ok = await asyncio.to_thread(ctx.memory.delete_automation, aid)
    eng = getattr(ctx, "automation_engine", None)
    if eng is not None and hasattr(eng, "wake"):
        eng.wake()
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "automation_id": aid}), summary=f"deleted automation #{aid}" if ok else "not found")


async def _handle_automation_run_now(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    aid = _parse_automation_id(args.get("automation_id"))
    if aid is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Invalid automation_id."}), summary="invalid id")
    eng = getattr(ctx, "automation_engine", None)
    if eng is None:
        eng = AutomationEngine(memory=ctx.memory, bus=ctx.bus, worker=ctx.worker, state=ctx.state)
    res = await eng.run_now(aid)
    return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ran automation #{aid}")


def register_automation_tools(registry: ToolRegistry) -> None:
    """Register event, file-watch & cron automation tools."""
    registry.register(
        ToolSpec(
            name="automation_create",
            description="Create a persistent cron, event-driven, or manual 1-click shortcut automation (cron, file_created, app_event, system_threshold, manual).",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "trigger_type": {"type": "string", "enum": ["cron", "file_created", "app_event", "system_threshold", "manual"]},
                    "trigger_config": {
                        "type": "object",
                        "properties": {
                            "expr": {"type": ["string", "null"], "description": "5-field cron expression when trigger_type='cron'."},
                            "path": {"type": ["string", "null"], "description": "Directory path to watch when trigger_type='file_created'."},
                            "pattern": {"type": ["string", "null"], "description": "Glob or app/window/event substring pattern."},
                            "cooldown_s": {"type": ["number", "null"], "description": "Minimum seconds between event firings."},
                        },
                    },
                    "action_prompt": {"type": "string"},
                    "enabled": {"type": ["boolean", "null"]},
                },
                "required": ["name", "trigger_type", "action_prompt"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_create,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_list",
            description="List all configured cron and event automations.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_automation_list,
            mutating=False,
            worker_allowed=True,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_toggle",
            description="Enable or disable an automation by ID.",
            parameters={
                "type": "object",
                "properties": {
                    "automation_id": {"type": "integer"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["automation_id", "enabled"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_toggle,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_delete",
            description="Delete an automation by ID.",
            parameters={"type": "object", "properties": {"automation_id": {"type": "integer"}}, "required": ["automation_id"]},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_delete,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
    registry.register(
        ToolSpec(
            name="automation_run_now",
            description="Trigger an existing automation immediately on an isolated background worker lane.",
            parameters={"type": "object", "properties": {"automation_id": {"type": "integer"}}, "required": ["automation_id"]},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_automation_run_now,
            mutating=True,
            worker_allowed=False,
            source="automations",
        )
    )
