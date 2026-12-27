"""Hybrid Dual-Engine bridge routing workspace coding turns to warm multi-turn `agy.exe` sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path
import re
import time
from typing import Any, Final

from core.cognition.zero_stall_guard import is_conversational_continuation
from core.rsi.agy_session import (
    AgyAuthError,
    AgyError,
    AgyNotFoundError,
    AgyQuotaExhaustedError,
    AgyStepEvent,
    AgyStreamSession,
    resolve_agy_command_prefix,
)

AGY_DEFAULT_CHAT_MODEL: Final[str] = "gemini-4-neon-medium"
AGY_CHAT_MODELS: Final[tuple[tuple[str, str, str], ...]] = (
    ("gemini-pro-orchestrator-neon", "AGY Orchestrator Neon (Deep Coding)", "deep"),
    ("gemini-4-neon-medium", "AGY Gemini 4 Neon (Balanced Agent)", "latest"),
    ("gemini-helium-medium", "AGY Gemini Helium (Fast Coding)", "quick"),
)

_NATIVE_ONLY_INTENT_RE = re.compile(
    r"(?:@window:|@tab:|\b(?:"
    r"chrome|google\s+chrome|msedge|microsoft\s+edge|brave|firefox|browser|open\s+in\s+\w+|"
    r"launch\s+(?:app|chrome|edge|notepad|spotify|discord)|screen\s*capture|screenshot|my\s+screen|"
    r"active\s+window|clipboard|celestia|throne|parliament|conclave|shades?|decree|gremory|athena|"
    r"naberius|istaroth|asmoday|ronova|logos|remember\s+that|forget\s+memory|my\s+memories|"
    r"voice|speak\s+aloud|rsi_run|rsi_backlog|rsi_campaign|launch\s+a\s+parallel\s+rsi"
    r")\b)",
    re.I,
)

_CODING_AGENT_INTENT_RE = re.compile(
    r"\b(?:"
    r"build|implement|refactor|rewrite|debug|diagnose|fix|patch|edit|modify|create|add|remove|delete|rename|"
    r"test|pytest|vitest|tsc|typecheck|lint|compile|website|landing\s+page|html|css|js|ts|tsx|jsx|python|"
    r"component|module|endpoint|api|route|database|sqlite|migration|schema|bug|traceback|exception|stack\s*trace|"
    r"architecture|codebase|repo|git|diff|commit|script|function|class|method|algorithm|optimize|performance"
    r")\b",
    re.I,
)


def is_agy_chat_available(agy_binary: str = "") -> bool:
    """Return True if local `agy.exe` CLI can be resolved on disk."""
    try:
        prefix = resolve_agy_command_prefix(agy_binary=agy_binary)
        return bool(prefix)
    except Exception:
        return False


def classify_hybrid_engine_route(
    user_text: str,
    *,
    workspace_path: str,
    provider_override: str = "",
    model_override: str = "",
    shade_directive: Any = None,
    has_vision_or_attachments: bool = False,
    last_turn_provider: str = "",
    last_assistant_text: str = "",
    agy_available: bool = True,
) -> dict[str, str]:
    """Choose between warm `agy.exe` coding agent and Native Kiri loop."""
    prov_ov = str(provider_override or "").strip().lower()
    mod_ov = str(model_override or "").strip()

    if prov_ov == "agy":
        if not agy_available:
            return {"engine": "kiri_native", "reason": "agy_unavailable_fallback", "model": ""}
        return {"engine": "agy", "reason": "explicit_provider_agy", "model": mod_ov or AGY_DEFAULT_CHAT_MODEL}

    if prov_ov:
        return {"engine": "kiri_native", "reason": f"explicit_provider_{prov_ov}", "model": mod_ov}

    if not agy_available:
        return {"engine": "kiri_native", "reason": "agy_not_found", "model": ""}
    if shade_directive is not None:
        return {"engine": "kiri_native", "reason": "shade_directive", "model": ""}
    if has_vision_or_attachments:
        return {"engine": "kiri_native", "reason": "vision_or_attachment_turn", "model": ""}

    ws_clean = str(workspace_path or "").strip()
    if not ws_clean or not Path(ws_clean).is_dir():
        return {"engine": "kiri_native", "reason": "no_active_workspace", "model": ""}

    txt = str(user_text or "").strip()
    if _NATIVE_ONLY_INTENT_RE.search(txt):
        return {"engine": "kiri_native", "reason": "kiri_native_os_or_pantheon", "model": ""}

    if _CODING_AGENT_INTENT_RE.search(txt):
        return {"engine": "agy", "reason": "workspace_coding_intent", "model": mod_ov or AGY_DEFAULT_CHAT_MODEL}

    if str(last_turn_provider or "").strip().lower() == "agy" and is_conversational_continuation(
        txt,
        last_assistant_text=last_assistant_text,
        had_prior_tools=True,
    ):
        return {"engine": "agy", "reason": "agy_warm_followup", "model": mod_ov or AGY_DEFAULT_CHAT_MODEL}

    return {"engine": "kiri_native", "reason": "general_conversation", "model": ""}


def _map_trust_mode_to_agy_mode(trust_mode: str) -> str:
    tm = str(trust_mode or "full_auto").strip().lower()
    if tm == "plan":
        return "plan"
    if tm == "supervised":
        return "accept-edits"
    return "auto"


def _map_effort_to_agy(effort_override: str) -> str:
    eff = str(effort_override or "").strip().lower()
    if eff in ("low", "medium", "high", "xhigh", "max"):
        return eff
    if eff == "minimal":
        return "low"
    return "medium"


def get_last_assistant_turn_meta(memory: Any, thread_id: str) -> tuple[str, str]:
    """Return `(last_provider, last_assistant_text)` for `thread_id` (best-effort)."""
    if memory is None or not hasattr(memory, "list_thread_messages"):
        return "", ""
    try:
        rows = memory.list_thread_messages(str(thread_id or "default"), limit=12) or []
        for row in reversed(rows):
            if not isinstance(row, Mapping):
                continue
            if str(row.get("role") or "").strip().lower() == "assistant":
                src = str(row.get("source") or "").strip().lower()
                if src in ("rsi_engine", "background_worker", "curiosity_wondering", "episodic_recall", "project_orchestrator"):
                    continue
                return str(row.get("provider") or "").strip(), str(row.get("content") or "").strip()[:500]
    except Exception:
        pass
    return "", ""


def clear_agy_chat_session_meta(memory: Any, thread_id: str) -> None:
    """Clear stored warm `agy.exe` conversation pointer when a thread is cleared or rewound."""
    if memory is None or not hasattr(memory, "set_meta"):
        return
    tid = str(thread_id or "default").strip() or "default"
    try:
        memory.set_meta(f"agy_chat_conv:{tid}", "")
        memory.set_meta(f"agy_chat_ws:{tid}", "")
    except Exception:
        pass


async def run_agy_chat_turn(
    user_text: str,
    *,
    thread_id: str,
    workspace_path: str,
    memory: Any = None,
    trust_mode: str = "full_auto",
    model: str = AGY_DEFAULT_CHAT_MODEL,
    effort_override: str = "",
    agy_binary: str = "",
    turn_timeout_s: float = 300.0,
    cancel_event: asyncio.Event | None = None,
    on_text_delta: Callable[[str], None] | None = None,
    on_reasoning_delta: Callable[[str], None] | None = None,
    on_tool_trace: Callable[[dict[str, Any]], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    session_factory: Callable[..., Any] | None = None,
) -> Any | None:
    """Run one chat turn through a warm multi-turn `AgyStreamSession`; returns `None` to fall back."""
    from core.brain import BrainResponse

    ws_dir = Path(str(workspace_path or "").strip()).resolve()
    if not ws_dir.is_dir():
        return None
    norm_ws = str(ws_dir).lower()
    tid = str(thread_id or "default").strip() or "default"

    prev_conv: str | None = None
    if memory is not None and hasattr(memory, "get_meta"):
        try:
            saved_ws = str(memory.get_meta(f"agy_chat_ws:{tid}", "") or "").strip().lower()
            saved_conv = str(memory.get_meta(f"agy_chat_conv:{tid}", "") or "").strip()
            if saved_conv and saved_ws == norm_ws:
                prev_conv = saved_conv
        except Exception:
            prev_conv = None

    eff_model = str(model or AGY_DEFAULT_CHAT_MODEL).strip() or AGY_DEFAULT_CHAT_MODEL
    eff_mode = _map_trust_mode_to_agy_mode(trust_mode)
    eff_effort = _map_effort_to_agy(effort_override)
    traces_by_id: dict[str, dict[str, Any]] = {}
    trace_order: list[str] = []
    thought_chunks: list[str] = []
    streamed_text = False
    t0 = time.monotonic()

    def _handle_step(ev: AgyStepEvent) -> None:
        nonlocal streamed_text
        if ev.thought_delta:
            thought_chunks.append(ev.thought_delta)
            if callable(on_reasoning_delta):
                try:
                    on_reasoning_delta(ev.thought_delta)
                except Exception:
                    pass
        if ev.text_delta:
            streamed_text = True
            if callable(on_text_delta):
                try:
                    on_text_delta(ev.text_delta)
                except Exception:
                    pass
        if ev.tool_name:
            tr_id = f"agy_{tid}_{ev.index}"
            state_low = str(ev.state or "").strip().lower()
            if state_low in ("error", "failed", "err"):
                tr_status = "err"
            elif state_low in ("done", "completed", "complete", "ok", "succeeded"):
                tr_status = "ok"
            else:
                tr_status = "running"
            entry = {
                "trace_id": tr_id,
                "tool_name": ev.tool_name,
                "status": tr_status,
                "args_preview": str(ev.tool_input_preview or ev.file_path or "")[:180],
                "summary": str(ev.summary or ev.tool_name)[:180],
                "output_preview": str(ev.tool_output_preview or ev.error_message or "")[:2000],
                "duration_ms": int(ev.elapsed_ms or 0),
            }
            if tr_id not in traces_by_id:
                trace_order.append(tr_id)
            traces_by_id[tr_id] = entry
            if callable(on_tool_trace):
                try:
                    on_tool_trace(dict(entry))
                except Exception:
                    pass
            if callable(on_status):
                label = f"AGY · Running {ev.tool_name}..." if tr_status == "running" else f"AGY · {ev.tool_name} ({tr_status})"
                try:
                    on_status(label)
                except Exception:
                    pass

    factory = session_factory or AgyStreamSession
    session = factory(
        cwd=ws_dir,
        agy_binary=agy_binary,
        model=eff_model,
        effort=eff_effort,
        conversation_id=prev_conv,
        turn_timeout_s=turn_timeout_s,
        mode=eff_mode,
    )

    try:
        if callable(on_status):
            try:
                on_status(f"AGY · Starting {eff_model}...")
            except Exception:
                pass
        await session.start()
        if cancel_event is not None and cancel_event.is_set():
            return BrainResponse(
                mood="chill",
                delay_seconds=0.0,
                bubble="",
                follow_up_mode="none",
                provider="agy",
                model=eff_model,
                cancelled=True,
            )
        result = await session.send_turn(user_text, on_step=_handle_step)
        if cancel_event is not None and cancel_event.is_set():
            return BrainResponse(
                mood="chill",
                delay_seconds=0.0,
                bubble=str(result.response or ""),
                follow_up_mode="none",
                provider="agy",
                model=eff_model,
                tool_traces=tuple(traces_by_id[k] for k in trace_order),
                cancelled=True,
            )
        if result.status == "error" and not str(result.response or "").strip():
            return None
        if result.conversation_id and memory is not None and hasattr(memory, "set_meta"):
            try:
                memory.set_meta(f"agy_chat_conv:{tid}", str(result.conversation_id))
                memory.set_meta(f"agy_chat_ws:{tid}", norm_ws)
            except Exception:
                pass
        final_traces = []
        for k in trace_order:
            tr = dict(traces_by_id[k])
            if tr.get("status") == "running":
                tr["status"] = "ok"
            final_traces.append(tr)
        reply = str(result.response or "").strip()
        if not streamed_text and reply and callable(on_text_delta):
            try:
                on_text_delta(reply)
            except Exception:
                pass
        _ = time.monotonic() - t0
        return BrainResponse(
            mood="copilot",
            delay_seconds=0.0,
            bubble=reply or "Done.",
            follow_up_mode="none",
            provider="agy",
            model=eff_model,
            raw_provider="agy",
            raw_model=eff_model,
            tool_calls_executed=len(final_traces),
            tool_traces=tuple(final_traces),
            subvocal="".join(thought_chunks)[-4000:],
        )
    except (AgyNotFoundError, AgyAuthError, AgyQuotaExhaustedError, AgyError):
        return None
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
    finally:
        close_fn = getattr(session, "close", None)
        if callable(close_fn):
            try:
                res_c = close_fn()
                if asyncio.iscoroutine(res_c):
                    await res_c
            except Exception:
                pass
