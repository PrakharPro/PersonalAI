"""Event-driven synapse bridging Win32 UIA semantic trees and fullscreen state to ToolForge."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
import re
import threading
from typing import Any, Final

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from plugins.senses._win32 import Rect
from plugins.senses.win32_uia_tree import (
    SemanticControl,
    snapshot_semantic_controls,
    summarize_semantic_controls,
    uia_tree_to_som_redacted,
)
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    capture_live_snapshot,
    evaluate_fullscreen_state,
)

_ACTION_TYPES: Final[frozenset[str]] = frozenset({"button", "hyperlink", "menuitem", "splitbutton"})
_ACTION_ROLES: Final[frozenset[str]] = frozenset({"dialog_action", "toast_action"})
_DESTRUCTIVE_TOKENS: Final[tuple[str, ...]] = (
    "format", "factory reset", "delete all", "erase", "wipe", "uninstall", "permanently delete", "shutdown",
)
_RESCUE_VERB_WEIGHTS: Final[tuple[tuple[str, float], ...]] = (
    ("try again", 0.55), ("retry", 0.52), ("reconnect", 0.48), ("reload", 0.45),
    ("repair", 0.44), ("continue", 0.36), ("dismiss", 0.34), ("close", 0.32),
    ("ok", 0.30), ("cancel", 0.24), ("details", 0.20),
)
_SLUG_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")


def _is_destructive_label(label: str) -> bool:
    low = str(label or "").strip().lower()
    return bool(low) and any(tok in low for tok in _DESTRUCTIVE_TOKENS)


def _build_uia_tool_slug(dialog_kind: str, dialog_title: str, hwnd: int) -> str:
    seed = f"{dialog_kind}:{dialog_title}:{int(hwnd or 0)}"
    digest = hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:6]
    tokens = [t for t in _SLUG_TOKEN_RE.findall(f"{dialog_kind} {dialog_title}".lower()) if t][:3]
    words = "_".join(tokens) if tokens else "window"
    max_words = max(1, 49 - len("uia_") - len(digest) - 1)
    words = words[:max_words].strip("_") or "window"
    return f"uia_{words}_{digest}"[:49].rstrip("_")


def _rank_action_controls(som_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    for row in som_rows:
        role = str(row.get("semantic_role") or "").strip().lower()
        ctype = str(row.get("control_type") or "").strip().lower()
        if role not in _ACTION_ROLES and ctype not in _ACTION_TYPES:
            continue
        name, aid = str(row.get("name") or ""), str(row.get("automation_id") or "")
        label = f"{name} {aid}".strip().lower()
        destructive = _is_destructive_label(label)
        score = 0.25 if ctype == "button" else 0.15
        for verb, weight in _RESCUE_VERB_WEIGHTS:
            if verb in label:
                score += weight
                break
        if destructive:
            score -= 0.75
        x, y = int(row.get("x") or 0), int(row.get("y") or 0)
        w, h = max(0, int(row.get("width") or 0)), max(0, int(row.get("height") or 0))
        ranked.append({
            "som_id": int(row.get("som_id") or 0), "name": name,
            "control_type": str(row.get("control_type") or ""), "automation_id": aid,
            "role": role, "center": [x + w // 2, y + h // 2], "rect": [x, y, w, h],
            "is_destructive": destructive, "rescue_score": round(score, 3),
        })
    ranked.sort(key=lambda item: (-item["rescue_score"], item["som_id"]))
    return ranked


def _rect_from_value(raw: Any) -> Rect | None:
    if isinstance(raw, Rect):
        return raw
    if isinstance(raw, Mapping):
        x, y = int(raw.get("left", raw.get("x", 0)) or 0), int(raw.get("top", raw.get("y", 0)) or 0)
        return Rect(x, y, int(raw.get("right", x + int(raw.get("width", 0) or 0)) or 0), int(raw.get("bottom", y + int(raw.get("height", 0) or 0)) or 0))
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return Rect(int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    return None


def _snapshot_from_mapping(raw: Mapping[str, Any], own_pid: int) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=int(raw.get("quns_state", 5) or 0), hwnd=int(raw.get("hwnd", 0) or 0),
        pid=int(raw.get("pid", 0) or 0), tid=int(raw.get("tid", 0) or 0),
        process=str(raw.get("process") or ""), title=str(raw.get("title") or ""),
        class_name=str(raw.get("class_name") or ""),
        is_visible_uncloaked=bool(raw.get("is_visible_uncloaked", True)),
        is_shell_or_desktop=bool(raw.get("is_shell_or_desktop", False)),
        is_maximized_with_chrome=bool(raw.get("is_maximized_with_chrome", False)),
        window_rect=_rect_from_value(raw.get("window_rect")),
        monitor_rect=_rect_from_value(raw.get("monitor_rect")),
        monitor_is_primary=bool(raw.get("monitor_is_primary", True)),
        own_pid=int(raw.get("own_pid", own_pid) or own_pid),
    )


@dataclass(frozen=True, slots=True)
class DesktopGroundingPlan:
    """Grounded, secret-redacted UIA dialog plan ready for ToolForge synthesis."""

    slug: str; tool_name: str; dialog_kind: str; dialog_title: str; hwnd: int
    is_fullscreen: bool; fullscreen_reason: str; blocked_by_fullscreen: bool
    control_count: int; action_controls: tuple[dict[str, Any], ...]
    message_summary: str; redacted_count: int; som_elements: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug, "tool_name": self.tool_name,
            "dialog_kind": self.dialog_kind, "dialog_title": self.dialog_title,
            "hwnd": self.hwnd, "is_fullscreen": self.is_fullscreen,
            "fullscreen_reason": self.fullscreen_reason,
            "blocked_by_fullscreen": self.blocked_by_fullscreen,
            "control_count": self.control_count,
            "action_controls": list(self.action_controls),
            "message_summary": self.message_summary,
            "redacted_count": self.redacted_count,
            "som_elements": list(self.som_elements),
        }


def _render_uia_inspector_tool_source(plan: DesktopGroundingPlan) -> tuple[str, str]:
    sample_label = ""
    if plan.action_controls:
        sample_label = str(plan.action_controls[0].get("name") or "")
    if not sample_label and plan.som_elements:
        sample_label = str(plan.som_elements[0].get("name") or "")

    code = (
        "from plugins.senses.win32_uia_tree import is_password_or_credential_control, redact_semantic_text, uia_tree_to_som_redacted\n\n"
        f"_DIALOG_KIND, _DIALOG_TITLE, _DEFAULT_HWND = {plan.dialog_kind!r}, {plan.dialog_title!r}, {int(plan.hwnd)!r}\n"
        f"_SNAPSHOT_ROWS = {list(plan.som_elements)!r}\n"
        f"_DESTRUCTIVE, _WEIGHTS = {_DESTRUCTIVE_TOKENS!r}, {_RESCUE_VERB_WEIGHTS!r}\n\n"
        "def _score_row(name, aid, ctype):\n"
        "    label = f'{name} {aid}'.strip().lower()\n"
        "    destructive = bool(label) and any(tok in label for tok in _DESTRUCTIVE)\n"
        "    score = 0.25 if ctype.lower() == 'button' else 0.15\n"
        "    for verb, weight in _WEIGHTS:\n"
        "        if verb in label:\n"
        "            score += weight; break\n"
        "    return destructive, round(score - (0.75 if destructive else 0.0), 3)\n\n"
        "def run(args, ctx):\n"
        "    opts = args if isinstance(args, dict) else {}\n"
        "    query = str(opts.get('query') or '').strip().lower()\n"
        "    action_filter = str(opts.get('action_filter') or '').strip().lower()\n"
        "    allow_destructive = bool(opts.get('allow_destructive', False))\n"
        "    eff_hwnd = int(opts.get('hwnd') or _DEFAULT_HWND or 0) or None\n"
        "    if bool(opts.get('live', False)):\n"
        "        rows = uia_tree_to_som_redacted(hwnd=eff_hwnd, query=query)\n"
        "    elif isinstance(opts.get('controls'), list):\n"
        "        rows = uia_tree_to_som_redacted(hwnd=eff_hwnd, tree_provider=lambda _h: opts['controls'], query=query)\n"
        "    else:\n"
        "        rows = list(_SNAPSHOT_ROWS)\n"
        "    matches = []\n"
        "    for row in rows:\n"
        "        name, _ = redact_semantic_text(str(row.get('name') or ''))\n"
        "        aid, _ = redact_semantic_text(str(row.get('automation_id') or ''))\n"
        "        ctype, role = str(row.get('control_type') or ''), str(row.get('semantic_role') or '')\n"
        "        if is_password_or_credential_control(name=name, control_type=ctype, automation_id=aid):\n"
        "            continue\n"
        "        if action_filter and action_filter not in role.lower() and action_filter not in ctype.lower():\n"
        "            continue\n"
        "        hay = ' '.join((name, aid, ctype, str(row.get('dialog_context') or ''), str(row.get('semantic_text') or ''))).lower()\n"
        "        if query and query not in hay:\n"
        "            continue\n"
        "        destructive, score = _score_row(name, aid, ctype)\n"
        "        if destructive and not allow_destructive:\n"
        "            continue\n"
        "        x, y = int(row.get('x') or 0), int(row.get('y') or 0)\n"
        "        w, h = max(0, int(row.get('width') or 0)), max(0, int(row.get('height') or 0))\n"
        "        matches.append({'name': name, 'control_type': ctype, 'automation_id': aid, 'role': role, 'center': [x + w // 2, y + h // 2], 'rect': [x, y, w, h], 'is_destructive': destructive, 'rescue_score': score})\n"
        "    matches.sort(key=lambda item: (-item['rescue_score'], item['name'].lower()))\n"
        "    return {'ok': True, 'tool_kind': 'win32_uia_grounding', 'dialog_kind': _DIALOG_KIND, 'dialog_title': _DIALOG_TITLE, 'hwnd': eff_hwnd or 0, 'query': query, 'matched_count': len(matches), 'total_controls': len(rows), 'has_match': bool(matches), 'recommended_action': matches[0] if matches else None, 'matches': matches}\n"
    )
    test_code = (
        f"r1 = run({{'query': {sample_label!r}}}, None)\n"
        "r2 = run({'query': '__no_matching_control_xyz__'}, None)\n"
        "assert r1.get('ok') is True and r1.get('has_match') is True\n"
        "assert r2.get('ok') is True and r2.get('has_match') is False\n"
        "assert r1.get('matched_count', 0) > r2.get('matched_count', 0)\n"
    )
    return code, test_code


class Win32WindowToolForgeSynapse:
    """Bridges Win32 UIA semantic trees and fullscreen evaluation into ToolForge."""

    def __init__(
        self,
        *,
        snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
        primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2,
    ) -> None:
        self._snapshot_provider = snapshot_provider or capture_live_snapshot
        self._primary_monitor_only = bool(primary_monitor_only)
        self._bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        self._lock = threading.RLock()
        self._stats = {"total_grounded": 0, "total_forged": 0, "total_blocked_fullscreen": 0}

    def evaluate_snapshot(self, snapshot: FullscreenSnapshot) -> FullscreenDecision:
        return evaluate_fullscreen_state(snapshot, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)

    def _emit(self, bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(topic=topic, payload=payload, source="win32_window_tool_forge_synapse", priority=priority))
            except Exception:
                pass

    def ground_desktop(
        self, *, hwnd: int | None = None, snapshot: FullscreenSnapshot | None = None,
        controls: Sequence[SemanticControl] | None = None, tree_provider: Callable[[int | None], Any] | None = None,
        query: str = "", dialog_only: bool = False, max_depth: int = 4, max_nodes: int = 48,
        allow_fullscreen: bool = False, own_pid: int | None = None,
    ) -> DesktopGroundingPlan:
        snap = snapshot
        if snap is None:
            try:
                snap = self._snapshot_provider(int(own_pid) if own_pid is not None else os.getpid())
            except Exception:
                snap = None
        if snap is not None:
            decision = self.evaluate_snapshot(snap)
            eff_hwnd, is_fs, fs_reason = int(hwnd if hwnd is not None else (snap.hwnd or 0)), bool(decision.is_fullscreen), str(decision.reason)
        else:
            eff_hwnd, is_fs, fs_reason = int(hwnd or 0), False, "snapshot_unavailable"

        ctrl_list = list(controls) if controls is not None else snapshot_semantic_controls(hwnd=eff_hwnd or None, max_depth=max_depth, max_nodes=max_nodes, tree_provider=tree_provider)
        summary = summarize_semantic_controls(ctrl_list)
        som_rows = uia_tree_to_som_redacted(hwnd=eff_hwnd or None, controls=ctrl_list, query=query, dialog_only=dialog_only, max_elements=max_nodes)
        slug = _build_uia_tool_slug(summary["dialog_kind"], summary["dialog_title"], eff_hwnd)
        with self._lock:
            self._stats["total_grounded"] += 1
        return DesktopGroundingPlan(
            slug=slug, tool_name=f"forged_{slug}", dialog_kind=str(summary["dialog_kind"]),
            dialog_title=str(summary["dialog_title"]), hwnd=eff_hwnd, is_fullscreen=is_fs,
            fullscreen_reason=fs_reason, blocked_by_fullscreen=bool(is_fs and not allow_fullscreen),
            control_count=len(som_rows), action_controls=tuple(_rank_action_controls(som_rows)),
            message_summary=" | ".join(summary["messages"]), redacted_count=int(summary["redacted_count"]),
            som_elements=tuple(som_rows),
        )

    def forge_tool_from_uia(
        self, *, tool_forge: Any, registry: ToolRegistry | None = None, bus: Any = None,
        hwnd: int | None = None, snapshot: FullscreenSnapshot | None = None,
        controls: Sequence[SemanticControl] | None = None, tree_provider: Callable[[int | None], Any] | None = None,
        query: str = "", dialog_only: bool = False, allow_fullscreen: bool = False, overwrite: bool = True,
    ) -> dict[str, Any]:
        plan = self.ground_desktop(
            hwnd=hwnd, snapshot=snapshot, controls=controls, tree_provider=tree_provider,
            query=query, dialog_only=dialog_only, allow_fullscreen=allow_fullscreen,
        )
        if plan.blocked_by_fullscreen:
            with self._lock:
                self._stats["total_blocked_fullscreen"] += 1
            payload = {"ok": False, "forged": False, "blocked_by_fullscreen": True, "fullscreen_reason": plan.fullscreen_reason, "plan": plan.to_dict()}
            self._emit(bus, "synapse.win32_uia_tool_forge.blocked", payload, priority=Priority.HIGH)
            return payload
        if plan.control_count == 0:
            return {"ok": False, "forged": False, "reason": "no_groundable_controls", "plan": plan.to_dict()}
        if registry is not None and hasattr(tool_forge, "bind_registry") and getattr(tool_forge, "registry", None) is None:
            tool_forge.bind_registry(registry)

        code, test_code = _render_uia_inspector_tool_source(plan)
        parameters = {
            "type": "object",
            "properties": {
                "query": {"type": ["string", "null"]}, "action_filter": {"type": ["string", "null"]},
                "hwnd": {"type": ["integer", "null"]}, "live": {"type": ["boolean", "null"]},
                "allow_destructive": {"type": ["boolean", "null"]},
            },
        }
        desc = f"Grounded Win32 UIA tool for [{plan.dialog_kind}] {plan.dialog_title}".strip()[:160]
        res = tool_forge.forge_tool(plan.slug, desc, parameters, code, test_code=test_code, verify_behavior=False, tier="READ_ONLY", overwrite=overwrite)
        if not res.get("ok"):
            return {"ok": False, "forged": False, "slug": plan.slug, "error": res.get("error", "forge_failed"), "plan": plan.to_dict()}
        tool_meta = dict(res.get("tool") or {})
        reg_name = str(tool_meta.get("name") or plan.tool_name)
        with self._lock:
            self._stats["total_forged"] += 1
        self._emit(bus, "synapse.win32_uia_tool_forge.forged", {"slug": plan.slug, "name": reg_name, "dialog_kind": plan.dialog_kind, "hwnd": plan.hwnd})
        return {"ok": True, "forged": True, "slug": plan.slug, "name": reg_name, "tool": tool_meta, "plan": plan.to_dict()}

    def register_bridge_tools(self, registry: ToolRegistry, tool_forge: Any, *, bus: Any = None) -> None:
        """Register the ``win32_uia_forge_tool`` bridge into ``ToolRegistry``."""
        synapse = self

        async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            eff_bus = bus if bus is not None else getattr(ctx, "bus", None)
            action = str(args.get("action") or "inspect").strip().lower()
            hwnd = int(args["hwnd"]) if args.get("hwnd") is not None else None
            raw_controls = args.get("controls")
            tree_provider = (lambda _h: raw_controls) if isinstance(raw_controls, list) else None
            raw_snap = args.get("snapshot")
            snap = _snapshot_from_mapping(raw_snap, os.getpid()) if isinstance(raw_snap, Mapping) else None
            common = dict(hwnd=hwnd, snapshot=snap, tree_provider=tree_provider, query=str(args.get("query") or ""), dialog_only=bool(args.get("dialog_only", False)), allow_fullscreen=bool(args.get("allow_fullscreen", False)))
            if action == "inspect":
                plan = synapse.ground_desktop(**common)
                return ToolResult(ok=True, output=json.dumps({"ok": True, "action": "inspect", "fullscreen": {"is_fullscreen": plan.is_fullscreen, "reason": plan.fullscreen_reason}, "plan": plan.to_dict()}, ensure_ascii=False), summary=f"inspected {plan.dialog_kind} ({plan.control_count} controls)")
            if action == "forge":
                res = synapse.forge_tool_from_uia(tool_forge=tool_forge, registry=registry, bus=eff_bus, overwrite=bool(args.get("overwrite", True)), **common)
                return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"forge uia tool {'ok' if res.get('ok') else res.get('reason', 'blocked')}")
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action!r}"}), summary="invalid action")

        def _tier_resolver(args: dict[str, Any]) -> ToolTier:
            return ToolTier.READ_ONLY if str(args.get("action") or "inspect").strip().lower() == "inspect" else ToolTier.SAFE_WRITE

        registry.register(ToolSpec(
            name="win32_uia_forge_tool",
            description="Ground a Windows UIA dialog/error tree (with fullscreen guard & secret redaction) and optionally forge a live READ_ONLY inspection tool.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["inspect", "forge"]}, "hwnd": {"type": ["integer", "null"]},
                    "query": {"type": ["string", "null"]}, "dialog_only": {"type": ["boolean", "null"]},
                    "allow_fullscreen": {"type": ["boolean", "null"]}, "overwrite": {"type": ["boolean", "null"]},
                    "controls": {"type": ["array", "null"]}, "snapshot": {"type": ["object", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE, tier_resolver=_tier_resolver, handler=_handle,
            mutating=True, worker_allowed=False, source="forge_synapse",
        ))

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)


_DEFAULT_SYNAPSE = Win32WindowToolForgeSynapse()


def get_win32_window_tool_forge_synapse() -> Win32WindowToolForgeSynapse:
    """Return the process-wide default Win32WindowToolForgeSynapse."""
    return _DEFAULT_SYNAPSE
