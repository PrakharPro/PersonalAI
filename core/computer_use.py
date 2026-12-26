from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
import hashlib
import html
import io
import json
import logging
import math
import re
import time
import uuid
from typing import Any, Awaitable, Callable

from core.bus import Event, Priority
from core.tools.artifact_tools import emit_artifact_to_context, get_artifact_store
from core.tools.gui_tools import check_gui_abort
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

ObserveFn = Callable[[int, int | None], Awaitable[dict[str, Any]]]
ActFn = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
ArtifactFn = Callable[[dict[str, Any]], Any]


def _make_thumbnail_b64(image_b64: str | None, *, max_width: int = 360) -> str:
    if not image_b64:
        return ""
    try:
        from PIL import Image

        raw = base64.b64decode(image_b64)
        with Image.open(io.BytesIO(raw)) as im:
            im = im.convert("RGB")
            if im.width > max_width:
                nh = max(1, int(round(im.height * (max_width / float(im.width)))))
                im = im.resize((max_width, nh))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=68)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return image_b64[:40_000]


def _compute_state_hash(obs: dict[str, Any]) -> str:
    h = hashlib.sha256()
    explicit = obs.get("state_hash")
    if explicit:
        return str(explicit)
    img_b64 = obs.get("image_b64")
    if isinstance(img_b64, str) and img_b64:
        try:
            from PIL import Image

            raw = base64.b64decode(img_b64)
            with Image.open(io.BytesIO(raw)) as im:
                tiny = im.convert("L").resize((16, 16))
                h.update(tiny.tobytes())
        except Exception:
            h.update(img_b64[:2048].encode("ascii", errors="ignore"))
    elements = obs.get("elements") or []
    sig_elems = [
        (str(e.get("name", ""))[:40], str(e.get("value", ""))[:40], bool(e.get("focused", False)))
        for e in elements[:40]
        if isinstance(e, dict)
    ]
    h.update(json.dumps(sig_elems, sort_keys=True).encode("utf-8"))
    ocr_txt = str(obs.get("ocr_text") or "")[:600]
    h.update(ocr_txt.encode("utf-8", errors="ignore"))
    url = str(obs.get("active_url") or "")
    h.update(url.encode("utf-8", errors="ignore"))
    return h.hexdigest()[:16]


async def _default_observe(step: int, target_hwnd: int | None) -> dict[str, Any]:
    from core.vision import capture_screen_on_demand, extract_screen_ocr
    from core.vision_som import enumerate_uia_elements

    cap_task = asyncio.to_thread(capture_screen_on_demand, target_hwnd=target_hwnd, max_dimension=1600, quality=78)
    uia_task = enumerate_uia_elements(max_elements=60, target_hwnd=target_hwnd)
    cap_res, uia_res = await asyncio.gather(cap_task, uia_task, return_exceptions=True)
    if isinstance(cap_res, BaseException):
        raise cap_res
    if isinstance(uia_res, BaseException) and not isinstance(uia_res, Exception):
        raise uia_res
    if cap_res is None:
        raise RuntimeError("Screen capture returned no frame")
    cap = cap_res
    if isinstance(uia_res, Exception):
        logger.warning("UIA enumeration failed during computer-use observe: %s", uia_res)
        uia_objs: list[Any] = []
    else:
        uia_objs = list(uia_res) if uia_res is not None else []

    elements = [e.to_dict() for e in uia_objs if e is not None and hasattr(e, "to_dict")]
    ocr_words: list[dict[str, Any]] = []
    ocr_text = ""
    try:
        ocr_res = await extract_screen_ocr(cap.raw_bytes or cap.b64_jpeg, timeout_s=4.0)
        if isinstance(ocr_res, dict) and ocr_res.get("ok"):
            ocr_text = str(ocr_res.get("text") or "")[:1800]
            ocr_words = list(ocr_res.get("words") or [])[:120]
    except Exception:
        pass

    obs: dict[str, Any] = {
        "step": step,
        "hwnd": cap.hwnd or target_hwnd,
        "process": cap.process,
        "title": cap.target_title,
        "width": cap.width,
        "height": cap.height,
        "image_b64": cap.b64_jpeg,
        "elements": elements,
        "ocr_text": ocr_text,
        "ocr_words": ocr_words,
    }
    obs["state_hash"] = _compute_state_hash(obs)
    return obs


_DIAG_ERROR_RE = re.compile(
    r"(?:traceback|error:|exception|failed|assertionerror|syntaxerror|typeerror|"
    r"valueerror|modulenotfounderror|importerror|keyerror|attributeerror|err_|"
    r"http\s+[45]\d{2}|exit\s+code|panic:|fatal:)",
    re.IGNORECASE,
)


def extract_diagnostic_error_signals(ocr_text: str, *, max_signals: int = 6) -> list[str]:
    """Extract deduplicated error/failure lines from OCR text for read-only diagnostics."""
    cap = max(1, int(max_signals))
    signals: list[str] = []
    seen: set[str] = set()
    for raw_line in str(ocr_text or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line or not _DIAG_ERROR_RE.search(line):
            continue
        clipped = line[:180]
        key = clipped.lower()
        if key in seen:
            continue
        seen.add(key)
        signals.append(clipped)
        if len(signals) >= cap:
            break
    return signals


def _find_ocr_target_center(target: str, ocr_words: list[dict[str, Any]]) -> tuple[int, int] | None:
    q = str(target or "").strip().lower()
    if not q or not ocr_words:
        return None
    for w in ocr_words:
        if not isinstance(w, dict):
            continue
        wt = str(w.get("text") or "").strip().lower()
        if wt and (wt == q or q in wt):
            cx = int(w.get("x", 0)) + max(1, int(w.get("w", 1))) // 2
            cy = int(w.get("y", 0)) + max(1, int(w.get("h", 1))) // 2
            return cx, cy
    return None


async def _default_act(plan: dict[str, Any], obs: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from core.tools.gui_tools import _handle_gui_act

    if not isinstance(plan, Mapping):
        return {"ok": False, "action": "", "method": "invalid", "error": "plan must be a mapping"}
    if not isinstance(obs, Mapping):
        obs = {}

    action = str(plan.get("action") or "").strip().lower()
    if not action or action == "wait":
        raw_sec = plan.get("seconds")
        sec = 0.5
        if raw_sec is not None and not isinstance(raw_sec, bool):
            try:
                parsed_sec = float(raw_sec)
                if math.isfinite(parsed_sec):
                    sec = max(0.0, min(3.0, parsed_sec))
            except (TypeError, ValueError):
                sec = 0.5
        await asyncio.sleep(sec)
        return {"ok": True, "action": "wait", "method": "sleep"}

    # 1) Browser RPC route if planner emits browser_* action
    if action.startswith("browser_"):
        from core.tools.web_tools import _call_browser_rpc

        rpc_act = action[len("browser_") :]
        try:
            res = await _call_browser_rpc(ctx, rpc_act, dict(plan))
        except Exception as exc:
            return {"ok": False, "action": action, "method": "browser_rpc", "error": f"{type(exc).__name__}: {exc}"}
        if res is None:
            return {"ok": False, "action": action, "method": "browser_rpc", "error": "browser RPC returned no result"}
        return {"ok": res.ok, "action": action, "method": "browser_rpc", "output": str(res.output or "")[:300]}

    # 2) UIA element resolution -> OCR word center fallback -> explicit x/y
    gui_args: dict[str, Any] = {
        "action": action,
        "x": plan.get("x"),
        "y": plan.get("y"),
        "to_x": plan.get("to_x"),
        "to_y": plan.get("to_y"),
        "som_id": plan.get("som_id"),
        "name": plan.get("target") or plan.get("name"),
        "hwnd": obs.get("hwnd"),
        "text": plan.get("text"),
        "keys": plan.get("keys"),
        "scroll_delta": plan.get("scroll_delta"),
        "clear": plan.get("clear", True),
        "submit": plan.get("submit", False),
    }

    method = "gui_act"
    if action in ("click", "double_click", "right_click", "set_value") and gui_args["x"] is None and gui_args["som_id"] is None:
        target_str = str(gui_args["name"] or "").strip()
        # Try matching in observed UIA list first
        matched_uia = None
        for el in obs.get("elements") or []:
            if isinstance(el, dict) and target_str and target_str.lower() in str(el.get("name", "")).lower():
                matched_uia = el
                break
        if matched_uia is not None and isinstance(matched_uia.get("center"), list) and len(matched_uia["center"]) == 2:
            gui_args["x"], gui_args["y"] = int(matched_uia["center"][0]), int(matched_uia["center"][1])
            method = "uia_element"
        else:
            # Fallback to WinRT OCR word box center
            ocr_xy = _find_ocr_target_center(target_str, obs.get("ocr_words") or [])
            if ocr_xy is not None:
                gui_args["x"], gui_args["y"] = ocr_xy
                method = "ocr_word_center"

    try:
        res = await _handle_gui_act(gui_args, ctx)
    except Exception as exc:
        return {"ok": False, "action": action, "method": method, "error": f"{type(exc).__name__}: {exc}"}
    if res is None:
        return {"ok": False, "action": action, "method": method, "error": "gui_act returned no result"}
    return {"ok": res.ok, "action": action, "method": method, "summary": res.summary, "output": str(res.output or "")[:300]}


def _render_replay_html(goal: str, status: str, summary: str, steps: list[dict[str, Any]]) -> str:
    safe_goal = html.escape(goal)
    safe_summary = html.escape(summary)
    status_color = "#10B981" if status == "completed" else ("#F59E0B" if status == "aborted" else "#EF4444")

    cards: list[str] = []
    for st in steps:
        idx = int(st.get("step", 0))
        thought = html.escape(str(st.get("thought") or ""))
        action = html.escape(str(st.get("action") or ""))
        target = html.escape(str(st.get("target") or ""))
        delta = bool(st.get("verified_delta", False))
        ms = int(st.get("elapsed_ms", 0))
        thumb = str(st.get("thumb_b64") or "")
        badge_cls = "delta-yes" if delta else "delta-no"
        badge_txt = "UI Changed" if delta else "No Delta"
        img_tag = (
            f'<img src="data:image/jpeg;base64,{thumb}" alt="Step {idx}" />'
            if thumb
            else '<div class="no-img">No frame captured</div>'
        )
        cards.append(
            f'<div class="step-card" data-step="{idx}">'
            f'<div class="step-top"><span class="step-num">Step {idx}</span>'
            f'<span class="pill {badge_cls}">{badge_txt}</span>'
            f'<span class="ms">{ms}ms</span></div>'
            f'<div class="frame">{img_tag}</div>'
            f'<div class="act"><code>{action}</code> {target}</div>'
            f'<p class="thought">{thought}</p>'
            f"</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Kiri Computer-Use Replay — {safe_goal}</title>
<style>
  :root {{ --bg:#090A0F; --panel:#12141F; --border:rgba(255,255,255,0.09); --text:#F3F4F6; --muted:#9CA3AF; --accent:#7C6CFF; }}
  body {{ margin:0; padding:22px; background:var(--bg); color:var(--text); font-family:'Segoe UI',Inter,system-ui,sans-serif; }}
  .wrap {{ max-width:1080px; margin:0 auto; }}
  header {{ background:var(--panel); border:1px solid var(--border); border-left:4px solid {status_color}; border-radius:14px; padding:18px 20px; margin-bottom:18px; }}
  .eyebrow {{ font-size:11px; text-transform:uppercase; letter-spacing:.12em; color:{status_color}; font-weight:700; }}
  h1 {{ margin:6px 0 8px; font-size:20px; }}
  .summary {{ margin:0; font-size:13.5px; color:#D1D5DB; }}
  .strip {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(270px,1fr)); gap:14px; }}
  .step-card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:12px; display:flex; flex-direction:column; gap:8px; }}
  .step-top {{ display:flex; align-items:center; gap:8px; font-size:12px; }}
  .step-num {{ font-weight:700; color:#C4B5FD; }}
  .ms {{ margin-left:auto; color:var(--muted); font-size:11px; }}
  .pill {{ padding:2px 7px; border-radius:999px; font-size:10.5px; font-weight:600; }}
  .delta-yes {{ background:rgba(16,185,129,.18); color:#34D399; }}
  .delta-no {{ background:rgba(245,158,11,.18); color:#FBBF24; }}
  .frame {{ background:#05060A; border-radius:8px; overflow:hidden; border:1px solid var(--border); min-height:110px; display:flex; align-items:center; justify-content:center; }}
  .frame img {{ width:100%; height:auto; display:block; }}
  .no-img {{ color:var(--muted); font-size:12px; padding:24px; }}
  .act {{ font-size:12.5px; color:#E5E7EB; }}
  code {{ background:rgba(124,108,255,.2); color:#DDD6FE; padding:2px 6px; border-radius:5px; }}
  .thought {{ margin:0; font-size:12px; color:var(--muted); line-height:1.4; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="eyebrow">Kiri Computer-Use Replay &middot; {html.escape(status.upper())} &middot; {len(steps)} Step(s)</div>
    <h1>{safe_goal}</h1>
    <p class="summary">{safe_summary}</p>
  </header>
  <div class="strip">{"".join(cards)}</div>
</div>
</body>
</html>"""


class ComputerUseAgent:
    """Closed-loop Observe -> Plan -> Act -> Verify autonomous desktop/browser agent with Action Replay."""

    def __init__(self, *, post_act_delay_s: float = 0.25, fullscreen_synapse: Any = None) -> None:
        if isinstance(post_act_delay_s, bool) or not isinstance(post_act_delay_s, (int, float)):
            raise ValueError("post_act_delay_s must be a non-negative finite number")
        delay = float(post_act_delay_s)
        if not math.isfinite(delay) or delay < 0.0:
            raise ValueError("post_act_delay_s must be a non-negative finite number")
        self._post_act_delay_s = delay
        self._fullscreen_synapse = fullscreen_synapse

    async def capture_diagnostic_preview(
        self,
        goal: str,
        *,
        target_hwnd: int | None = None,
        observe_fn: ObserveFn | None = None,
        bus: Any = None,
        max_elements: int = 25,
    ) -> dict[str, Any]:
        """Run a strictly read-only Observe capture with OCR error signals and compact UIA elements."""
        t0 = time.monotonic()

        def _err(status: str, message: str) -> dict[str, Any]:
            return {
                "ok": False, "status": status, "read_only": True, "mutating": False,
                "actions_executed": 0, "error": message, "window": {}, "state_hash": "",
                "ocr_excerpt": "", "error_signals": [], "interactive_elements": [],
                "thumb_b64": "", "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        clean_goal = str(goal or "").strip()
        if not clean_goal:
            return _err("error", "goal must not be empty.")
        if target_hwnd is not None and (isinstance(target_hwnd, bool) or not isinstance(target_hwnd, int) or target_hwnd <= 0):
            return _err("error", "target_hwnd must be a positive integer.")
        abort_reason = check_gui_abort()
        if abort_reason:
            return _err("aborted", abort_reason)
        do_observe = observe_fn or _default_observe
        try:
            raw_obs = await do_observe(1, target_hwnd)
        except Exception as exc:
            return _err("capture_unavailable", f"{type(exc).__name__}: {exc}")
        if not isinstance(raw_obs, Mapping):
            return _err("capture_unavailable", "Observe returned invalid state.")

        obs = dict(raw_obs)
        state_hash = _compute_state_hash(obs)
        thumb_b64 = _make_thumbnail_b64(obs.get("image_b64"))
        ocr_excerpt = str(obs.get("ocr_text") or "")[:900]
        error_signals = extract_diagnostic_error_signals(ocr_excerpt)
        interactive_elements = [
            {k: el.get(k) for k in ("som_id", "name", "control_type", "value", "center", "focused") if el.get(k) not in (None, "")}
            for el in (obs.get("elements") or [])[:max(1, int(max_elements))]
            if isinstance(el, Mapping)
        ]
        window_meta = {
            "hwnd": obs.get("hwnd") if obs.get("hwnd") is not None else target_hwnd,
            "process": str(obs.get("process") or ""),
            "title": str(obs.get("title") or ""),
            "width": obs.get("width"),
            "height": obs.get("height"),
        }
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(
                    topic="computer_use.diagnostic_capture",
                    payload={
                        "goal": clean_goal, "status": "captured", "read_only": True,
                        "window": window_meta, "state_hash": state_hash,
                        "error_signal_count": len(error_signals),
                        "element_count": len(interactive_elements), "elapsed_ms": elapsed_ms,
                    },
                    source="computer_use", priority=Priority.NORMAL,
                ))
            except Exception:
                pass
        return {
            "ok": True, "status": "captured", "read_only": True, "mutating": False,
            "actions_executed": 0, "goal": clean_goal, "window": window_meta,
            "state_hash": state_hash, "ocr_excerpt": ocr_excerpt,
            "error_signals": error_signals, "interactive_elements": interactive_elements,
            "thumb_b64": thumb_b64, "elapsed_ms": elapsed_ms,
        }

    async def trigger_debug_spiral_recovery(
        self, history: Any, *, now: float, window_s: float = 120.0, min_alternations: int = 14,
        dev_processes: Any = None, browser_processes: Any = None, target_hwnd: int | None = None,
        observe_fn: ObserveFn | None = None, bus: Any = None, observe_timeout_s: float = 2.0,
    ) -> dict[str, Any]:
        """Delegate debug-spiral recovery capture and planning to the grounded synapse."""
        from core.synapses.debug_spiral_computer_use_synapse import trigger_debug_spiral_recovery as _run_synapse

        kw: dict[str, Any] = dict(
            now=now, window_s=window_s, min_alternations=min_alternations, target_hwnd=target_hwnd,
            agent=self, observe_fn=observe_fn, bus=bus, observe_timeout_s=observe_timeout_s,
        )
        if dev_processes is not None:
            kw["dev_processes"] = dev_processes
        if browser_processes is not None:
            kw["browser_processes"] = browser_processes
        return await _run_synapse(history, **kw)

    async def _plan_next_step(
        self,
        goal: str,
        step: int,
        obs: dict[str, Any],
        history: list[dict[str, Any]],
        recovery_hint: str,
        brain: Any,
    ) -> dict[str, Any]:
        if brain is None:
            return {"thought": "No planner brain attached.", "action": "done", "done": True, "summary": "No planner brain available."}
        if not isinstance(obs, Mapping):
            obs = {}

        compact_elements = [
            {k: e.get(k) for k in ("som_id", "name", "control_type", "value", "center") if e.get(k) not in (None, "")}
            for e in (obs.get("elements") or [])[:35]
            if isinstance(e, dict)
        ]
        prompt_payload = {
            "goal": goal,
            "step": step,
            "window": {"title": obs.get("title", ""), "process": obs.get("process", ""), "hwnd": obs.get("hwnd")},
            "elements": compact_elements,
            "ocr_excerpt": str(obs.get("ocr_text") or "")[:900],
            "recent_steps": [
                {
                    "step": s["step"],
                    "action": s["action"],
                    "target": s.get("target"),
                    "verified_delta": s["verified_delta"],
                    "blocked": bool(s.get("blocked", False)),
                }
                for s in history[-5:]
            ],
            "recovery_hint": recovery_hint or None,
            "rescue_hint": obs.get("rescue_hint") or None,
            "fullscreen_guard": obs.get("fullscreen_guard") if isinstance(obs.get("fullscreen_guard"), Mapping) else None,
        }

        if callable(getattr(brain, "plan_step", None)):
            try:
                res = brain.plan_step(prompt_payload, obs)
                if asyncio.iscoroutine(res):
                    res = await res
            except Exception as exc:
                return {"thought": f"Planner failed: {exc}", "action": "error", "done": False, "error": f"{type(exc).__name__}: {exc}"}
            if isinstance(res, Mapping):
                return dict(res)
            return {"thought": "Planner returned invalid structure.", "action": "done", "done": True, "summary": "Planner output invalid."}

        if hasattr(brain, "call_structured_json"):
            try:
                resp = await brain.call_structured_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "You are Kiri's autonomous Windows Computer-Use Agent. Return ONLY a JSON object:\n"
                                '{"thought": "brief reasoning", "action": "click|double_click|right_click|type|set_value|hotkey|press|scroll|wait|done", '
                                '"target": "optional UI element name or text", "som_id": null, "x": null, "y": null, '
                                '"text": null, "keys": null, "scroll_delta": null, "done": false, "summary": ""}\n'
                                "Set done=true once the goal is visually verified complete."
                            ),
                        },
                        {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
                    ],
                    max_tokens=450,
                    timeout_s=25.0,
                    model_tier="agent",
                )
            except Exception as exc:
                return {"thought": f"Planner call failed: {exc}", "action": "error", "done": False, "error": f"{type(exc).__name__}: {exc}"}
            data = resp.get("data") if isinstance(resp, Mapping) else resp
            if isinstance(data, Mapping):
                return dict(data)
        return {"thought": "Planner returned invalid structure.", "action": "done", "done": True, "summary": "Planner output invalid."}

    async def execute(
        self,
        plan: Mapping[str, Any],
        obs: Mapping[str, Any],
        *,
        ctx: ToolContext | None = None,
        act_fn: ActFn | None = None,
        bus: Any = None,
        target_hwnd: int | None = None,
        fullscreen_synapse: Any = None,
        snapshot: Any = None,
    ) -> dict[str, Any]:
        """Evaluate win32_window fullscreen state via synapse before dispatching any desktop action."""
        synapse = fullscreen_synapse or self._fullscreen_synapse
        if synapse is None:
            from core.synapses.win32_window_computer_use_synapse import get_win32_window_computer_use_synapse

            synapse = get_win32_window_computer_use_synapse()
            if hasattr(synapse, "attach_to_agent"):
                synapse.attach_to_agent(self)

        eff_bus = bus or (ctx.bus if ctx is not None else None)
        guard = synapse.evaluate_fullscreen_before_action(
            plan,
            obs,
            target_hwnd=target_hwnd,
            snapshot=snapshot,
            bus=eff_bus,
        )
        guard_dict = (
            guard.to_dict()
            if hasattr(guard, "to_dict")
            else (dict(guard) if isinstance(guard, Mapping) else {})
        )
        allowed = bool(getattr(guard, "allowed", guard_dict.get("allowed", True)))
        if not allowed:
            action = str(plan.get("action") or "").strip().lower() if isinstance(plan, Mapping) else ""
            return {
                "ok": False,
                "blocked": True,
                "action": action,
                "method": "fullscreen_guard",
                "error": f"Blocked desktop action while fullscreen is active ({guard_dict.get('decision_reason', 'fullscreen')}).",
                "rescue_hint": str(guard_dict.get("rescue_hint") or ""),
                "fullscreen_guard": guard_dict,
            }

        if act_fn is not None:
            act_res = await act_fn(dict(plan), dict(obs))
        else:
            act_res = await _default_act(dict(plan), dict(obs), ctx or ToolContext(bus=eff_bus))
        if isinstance(act_res, dict):
            act_res["fullscreen_guard"] = guard_dict
        return act_res

    async def run_task(
        self,
        goal: str,
        *,
        max_steps: int = 12,
        target_hwnd: int | None = None,
        brain: Any = None,
        observe_fn: ObserveFn | None = None,
        act_fn: ActFn | None = None,
        bus: Any = None,
        on_artifact: ArtifactFn | None = None,
        tool_ctx: ToolContext | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            return {"ok": False, "status": "error", "error": "goal must not be empty.", "steps": []}

        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            return {"ok": False, "status": "error", "error": "max_steps must be a positive integer.", "steps": []}
        if target_hwnd is not None and (isinstance(target_hwnd, bool) or not isinstance(target_hwnd, int) or target_hwnd <= 0):
            return {"ok": False, "status": "error", "error": "target_hwnd must be a positive integer.", "steps": []}

        cap_steps = min(30, max_steps)
        do_observe = observe_fn or _default_observe
        ctx = tool_ctx or ToolContext(bus=bus, thread_id=thread_id, on_artifact=on_artifact)

        steps_log: list[dict[str, Any]] = []
        consecutive_unchanged = 0
        recovery_hint = ""
        status = "max_steps_reached"
        final_summary = f"Reached max_steps ({cap_steps}) without explicit completion."
        t_start = time.monotonic()

        current_obs: dict[str, Any] | None = None

        for step_num in range(1, cap_steps + 1):
            # Emergency kill-switch check before every single step
            abort_reason = check_gui_abort()
            if abort_reason:
                status = "aborted"
                final_summary = abort_reason
                break

            step_t0 = time.monotonic()
            # 1) OBSERVE
            if current_obs is not None:
                obs_before = current_obs
            else:
                try:
                    raw_obs_before = await do_observe(step_num, target_hwnd)
                except Exception as exc:
                    status = "error"
                    final_summary = f"Observe failed: {type(exc).__name__}: {exc}"
                    err_entry = {
                        "step": step_num,
                        "thought": final_summary,
                        "action": "error",
                        "target": "",
                        "ok": False,
                        "verified_delta": False,
                        "recovery_hint_used": recovery_hint or None,
                        "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                        "thumb_b64": "",
                    }
                    steps_log.append(err_entry)
                    self._emit_step_event(bus, clean_goal, err_entry)
                    break
                if not isinstance(raw_obs_before, Mapping):
                    status = "error"
                    final_summary = "Observe returned invalid state."
                    err_entry = {
                        "step": step_num,
                        "thought": final_summary,
                        "action": "error",
                        "target": "",
                        "ok": False,
                        "verified_delta": False,
                        "recovery_hint_used": recovery_hint or None,
                        "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                        "thumb_b64": "",
                    }
                    steps_log.append(err_entry)
                    self._emit_step_event(bus, clean_goal, err_entry)
                    break
                obs_before = dict(raw_obs_before)
            before_hash = _compute_state_hash(obs_before)

            # 2) PLAN
            used_hint = recovery_hint
            try:
                plan = await self._plan_next_step(clean_goal, step_num, obs_before, steps_log, recovery_hint, brain)
            except Exception as exc:
                status = "error"
                final_summary = f"Plan failed: {type(exc).__name__}: {exc}"
                err_entry = {
                    "step": step_num,
                    "thought": final_summary,
                    "action": "error",
                    "target": "",
                    "ok": False,
                    "verified_delta": False,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(err_entry)
                self._emit_step_event(bus, clean_goal, err_entry)
                break
            if not isinstance(plan, Mapping):
                status = "error"
                final_summary = "Planner returned invalid structure."
                err_entry = {
                    "step": step_num,
                    "thought": final_summary,
                    "action": "error",
                    "target": "",
                    "ok": False,
                    "verified_delta": False,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(err_entry)
                self._emit_step_event(bus, clean_goal, err_entry)
                break
            if str(plan.get("action") or "").strip().lower() == "error" and plan.get("error"):
                status = "error"
                final_summary = str(plan.get("error") or plan.get("thought") or "Planner error.")
                err_entry = {
                    "step": step_num,
                    "thought": str(plan.get("thought") or final_summary).strip(),
                    "action": "error",
                    "target": "",
                    "ok": False,
                    "verified_delta": False,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(err_entry)
                self._emit_step_event(bus, clean_goal, err_entry)
                break
            thought = str(plan.get("thought") or "").strip()
            action = str(plan.get("action") or "wait").strip().lower()
            target_label = str(plan.get("target") or plan.get("name") or (f"som#{plan['som_id']}" if plan.get("som_id") is not None else "")).strip()

            if bool(plan.get("done", False)) or action == "done":
                status = "completed"
                final_summary = str(plan.get("summary") or thought or "Goal completed.").strip()
                step_entry = {
                    "step": step_num,
                    "thought": thought,
                    "action": "done",
                    "target": target_label,
                    "ok": True,
                    "verified_delta": True,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(step_entry)
                self._emit_step_event(bus, clean_goal, step_entry)
                break

            # 3) ACT
            try:
                act_res = await self.execute(
                    dict(plan),
                    obs_before,
                    ctx=ctx,
                    act_fn=act_fn,
                    bus=bus,
                    target_hwnd=target_hwnd,
                )
            except Exception as exc:
                act_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

            if self._post_act_delay_s > 0 and act_fn is None:
                await asyncio.sleep(self._post_act_delay_s)

            # 4) VERIFY
            try:
                raw_obs_after = await do_observe(step_num, target_hwnd)
            except Exception as exc:
                status = "error"
                final_summary = f"Post-action observe failed: {type(exc).__name__}: {exc}"
                err_entry = {
                    "step": step_num,
                    "thought": final_summary,
                    "action": action,
                    "target": target_label,
                    "ok": False,
                    "verified_delta": False,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(err_entry)
                self._emit_step_event(bus, clean_goal, err_entry)
                break
            if not isinstance(raw_obs_after, Mapping):
                status = "error"
                final_summary = "Post-action observe returned invalid state."
                err_entry = {
                    "step": step_num,
                    "thought": final_summary,
                    "action": action,
                    "target": target_label,
                    "ok": False,
                    "verified_delta": False,
                    "recovery_hint_used": used_hint or None,
                    "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                    "thumb_b64": _make_thumbnail_b64(obs_before.get("image_b64")),
                }
                steps_log.append(err_entry)
                self._emit_step_event(bus, clean_goal, err_entry)
                break
            obs_after = dict(raw_obs_after)
            guard_info = act_res.get("fullscreen_guard") if isinstance(act_res, Mapping) else None
            is_blocked = bool(isinstance(act_res, Mapping) and act_res.get("blocked"))
            if isinstance(guard_info, Mapping):
                obs_after["fullscreen_guard"] = dict(guard_info)
            blocked_hint = ""
            if is_blocked:
                blocked_hint = str(
                    act_res.get("rescue_hint")
                    or (guard_info.get("rescue_hint") if isinstance(guard_info, Mapping) else "")
                    or ""
                ).strip()
                if blocked_hint:
                    obs_after["rescue_hint"] = blocked_hint
            after_hash = _compute_state_hash(obs_after)
            verified_delta = after_hash != before_hash
            current_obs = obs_after

            if is_blocked and blocked_hint:
                recovery_hint = blocked_hint
            elif verified_delta:
                consecutive_unchanged = 0
                recovery_hint = ""
            else:
                consecutive_unchanged += 1
                if consecutive_unchanged >= 2:
                    recovery_hint = (
                        f"Your last {consecutive_unchanged} actions produced NO visual/UIA change "
                        f"(last action: {action!r} target={target_label!r}). "
                        "Switch strategy: try a keyboard shortcut/hotkey, Tab/Enter navigation, scrolling, focusing the target window, or clicking via OCR text/coordinates."
                    )

            step_entry = {
                "step": step_num,
                "thought": thought,
                "action": action,
                "target": target_label,
                "ok": bool(act_res.get("ok", True)) if isinstance(act_res, dict) else True,
                "verified_delta": verified_delta,
                "recovery_hint_used": used_hint or None,
                "elapsed_ms": int((time.monotonic() - step_t0) * 1000),
                "thumb_b64": _make_thumbnail_b64(obs_after.get("image_b64")),
            }
            if is_blocked:
                step_entry["blocked"] = True
            if isinstance(guard_info, Mapping):
                step_entry["fullscreen_guard"] = dict(guard_info)
            steps_log.append(step_entry)
            self._emit_step_event(bus, clean_goal, step_entry)

        # Publish Action Replay Filmstrip HTML artifact
        replay_html = _render_replay_html(clean_goal, status, final_summary, steps_log)
        artifact_id = f"replay_{uuid.uuid4().hex[:8]}"
        art_record = get_artifact_store().publish(
            thread_id=thread_id,
            kind="html",
            title=f"Desktop Replay: {clean_goal[:64]}",
            content=replay_html,
            artifact_id=artifact_id,
            language="html",
        )
        if callable(on_artifact):
            try:
                cb_res = on_artifact(art_record)
                if asyncio.iscoroutine(cb_res):
                    await cb_res
            except Exception:
                logger.debug("Replay on_artifact callback failed", exc_info=True)
        elif bus is not None:
            emit_artifact_to_context(ToolContext(bus=bus, thread_id=thread_id), art_record)

        return {
            "ok": status == "completed",
            "status": status,
            "goal": clean_goal,
            "summary": final_summary,
            "step_count": len(steps_log),
            "steps": steps_log,
            "artifact_id": artifact_id,
            "replay_html": replay_html,
            "elapsed_ms": int((time.monotonic() - t_start) * 1000),
        }

    @staticmethod
    def _emit_step_event(bus: Any, goal: str, step_entry: dict[str, Any]) -> None:
        if bus is None or not hasattr(bus, "emit_nowait"):
            return
        try:
            bus.emit_nowait(
                Event(
                    topic="computer_use.step",
                    payload={
                        "goal": goal,
                        "step": step_entry["step"],
                        "action": step_entry["action"],
                        "target": step_entry["target"],
                        "thought": step_entry["thought"],
                        "verified_delta": step_entry["verified_delta"],
                        "elapsed_ms": step_entry["elapsed_ms"],
                    },
                    source="computer_use",
                    priority=Priority.NORMAL,
                )
            )
        except Exception:
            pass


_GLOBAL_COMPUTER_USE_AGENT = ComputerUseAgent()


def get_computer_use_agent() -> ComputerUseAgent:
    return _GLOBAL_COMPUTER_USE_AGENT


def register_computer_use_tools(
    registry: ToolRegistry,
    agent: ComputerUseAgent | None = None,
) -> ComputerUseAgent:
    """Register the `desktop_agent_run` closed-loop autonomous Computer-Use tool."""
    if registry is None or not callable(getattr(registry, "register", None)):
        raise ValueError("registry must be a valid ToolRegistry")
    cu_agent = agent or _GLOBAL_COMPUTER_USE_AGENT

    async def _handle_desktop_agent_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "goal is required."}), summary="empty goal")
        raw_max_steps = args.get("max_steps")
        if raw_max_steps is None:
            max_steps = 12
        elif isinstance(raw_max_steps, bool) or not isinstance(raw_max_steps, int) or raw_max_steps < 1:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "max_steps must be a positive integer."}),
                summary="invalid max_steps",
            )
        else:
            max_steps = min(30, raw_max_steps)

        raw_hwnd = args.get("target_hwnd")
        if raw_hwnd is None:
            hwnd = None
        elif isinstance(raw_hwnd, bool) or not isinstance(raw_hwnd, int) or raw_hwnd <= 0:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "target_hwnd must be a positive integer."}),
                summary="invalid target_hwnd",
            )
        else:
            hwnd = raw_hwnd

        res = await cu_agent.run_task(
            goal,
            max_steps=max_steps,
            target_hwnd=hwnd,
            brain=getattr(ctx, "brain", None),
            bus=ctx.bus,
            on_artifact=ctx.on_artifact,
            tool_ctx=ctx,
            thread_id=ctx.thread_id or "default",
        )
        compact_steps = [{k: v for k, v in s.items() if k != "thumb_b64"} for s in res.get("steps") or []]
        payload = {k: v for k, v in res.items() if k not in ("replay_html", "steps")}
        payload["steps"] = compact_steps
        return ToolResult(
            ok=bool(res.get("ok")),
            output=json.dumps(payload, ensure_ascii=False),
            summary=f"desktop_agent_run [{res.get('status')}] ({res.get('step_count', 0)} steps)",
        )

    registry.register(
        ToolSpec(
            name="desktop_agent_run",
            description=(
                "Run an autonomous closed-loop Windows Computer-Use Agent (Observe screenshot+UIA+OCR -> Plan -> Act -> Verify) "
                "to accomplish a multi-step GUI goal, with stuck-action recovery, Ctrl+Alt+Esc kill-switch, and an HTML Action Replay Filmstrip."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Natural-language desktop automation goal."},
                    "max_steps": {"type": ["integer", "null"], "description": "Maximum Observe-Plan-Act-Verify steps (1..30, default 12)."},
                    "target_hwnd": {"type": ["integer", "null"], "description": "Optional target window HWND."},
                },
                "required": ["goal"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_desktop_agent_run,
            mutating=True,
            worker_allowed=False,
            source="computer_use",
        )
    )
    return cu_agent
