from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.tools.catastrophic_fuse import is_catastrophic_command
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.workflows")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKFLOWS_PATH = PROJECT_ROOT / "data" / "workflows.json"
DEFAULT_WORKFLOW_RUNS_PATH = PROJECT_ROOT / "data" / "workflow_runs.json"

VALID_NODE_KINDS: tuple[str, ...] = ("prompt", "shell", "python", "web_fetch", "research", "canvas", "notify")
VALID_ON_ERROR: tuple[str, ...] = ("stop", "continue")

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

PromptRunnerFn = Callable[[str, dict[str, Any]], Awaitable[str]]
ToolRunnerFn = Callable[[str, dict[str, Any]], Awaitable[str]]


@dataclass(slots=True)
class WorkflowNode:
    id: str
    label: str
    kind: str  # prompt | shell | python | web_fetch | research | canvas | notify
    config: dict[str, Any] = field(default_factory=dict)
    if_contains: str = ""
    on_error: str = "stop"  # stop | continue

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "config": dict(self.config),
            "if_contains": self.if_contains,
            "on_error": self.on_error,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, index: int = 0) -> WorkflowNode:
        nid = str(raw.get("id") or f"step_{index + 1}").strip() or f"step_{index + 1}"
        label = str(raw.get("label") or nid).strip() or nid
        kind = str(raw.get("kind") or "prompt").strip().lower()
        if kind not in VALID_NODE_KINDS:
            raise ValueError(f"Invalid workflow node kind {kind!r}; expected one of: {', '.join(VALID_NODE_KINDS)}")
        on_err = str(raw.get("on_error") or "stop").strip().lower()
        if on_err not in VALID_ON_ERROR:
            on_err = "stop"
        cfg = dict(raw.get("config") or {}) if isinstance(raw.get("config"), Mapping) else {}
        return cls(
            id=nid,
            label=label,
            kind=kind,
            config=cfg,
            if_contains=str(raw.get("if_contains") or ""),
            on_error=on_err,
        )


def _parse_finite_timestamp(raw: Any, fallback: float) -> float:
    if raw is None or isinstance(raw, bool):
        return fallback
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return fallback
    return val if math.isfinite(val) else fallback


def _parse_timeout_s(
    raw: Any,
    *,
    default: float = 120.0,
    minimum: float = 1.0,
    maximum: float = 3600.0,
) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("Invalid timeout_s: expected positive finite number.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid timeout_s: expected positive finite number.") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError("Invalid timeout_s: expected positive finite number.")
    return max(minimum, min(maximum, val))


def _parse_positive_int(raw: Any, *, name: str) -> int:
    if raw is None or isinstance(raw, bool) or isinstance(raw, float):
        raise ValueError(f"Invalid {name}: expected positive integer.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid {name}: expected positive integer.") from exc
    else:
        raise ValueError(f"Invalid {name}: expected positive integer.")
    if val < 1:
        raise ValueError(f"Invalid {name}: must be >= 1.")
    return val


def _resolve_node_cwd(raw_cwd: Any, workspace_path: str) -> str:
    for candidate in (raw_cwd, workspace_path):
        if not isinstance(candidate, (str, Path)):
            continue
        raw_str = str(candidate).strip()
        if not raw_str or "\x00" in raw_str:
            continue
        try:
            cand_path = Path(raw_str)
            if cand_path.is_dir():
                return str(cand_path)
        except (OSError, ValueError):
            continue
    return str(PROJECT_ROOT)


def _build_shell_argv(command: str) -> list[str]:
    if sys.platform == "win32":
        return ["cmd.exe", "/c", command]
    return [shutil.which("sh") or "/bin/sh", "-c", command]


@dataclass(slots=True)
class WorkflowDefinition:
    id: str
    name: str
    description: str = ""
    nodes: list[WorkflowNode] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "nodes": [n.to_dict() for n in self.nodes],
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorkflowDefinition:
        wf_id = str(raw.get("id") or f"wf_{uuid.uuid4().hex[:8]}").strip()
        name = str(raw.get("name") or "Untitled Workflow").strip() or "Untitled Workflow"
        raw_nodes = raw.get("nodes") if isinstance(raw.get("nodes"), list) else []
        nodes = [WorkflowNode.from_dict(n, index=i) for i, n in enumerate(raw_nodes) if isinstance(n, Mapping)]
        raw_tags = raw.get("tags")
        if isinstance(raw_tags, str):
            tags = [raw_tags.strip()] if raw_tags.strip() else []
        elif isinstance(raw_tags, (list, tuple, set)):
            tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        else:
            tags = []
        now = time.time()
        return cls(
            id=wf_id,
            name=name,
            description=str(raw.get("description") or "").strip(),
            nodes=nodes,
            tags=tags,
            created_at=_parse_finite_timestamp(raw.get("created_at"), now),
            updated_at=_parse_finite_timestamp(raw.get("updated_at"), now),
        )


def _build_starter_templates() -> list[dict[str, Any]]:
    now = time.time()
    return [
        {
            "id": "tpl_pr_diff_reviewer",
            "name": "PR & Diff Reviewer",
            "description": "Collects current git diff/status, runs a senior code review pass, and publishes a structured review to Canvas.",
            "tags": ["git", "review", "engineering"],
            "created_at": now,
            "updated_at": now,
            "nodes": [
                {
                    "id": "diff",
                    "label": "Capture Git Diff",
                    "kind": "shell",
                    "config": {"command": "git status --short && git diff --stat"},
                    "if_contains": "",
                    "on_error": "stop",
                },
                {
                    "id": "review",
                    "label": "Deep Code Review",
                    "kind": "prompt",
                    "config": {
                        "prompt": "Review this repository diff for bugs, regressions, security issues, and missing tests.\n\nFocus: {{input}}\n\nDiff:\n{{steps.diff.output}}"
                    },
                    "if_contains": "",
                    "on_error": "stop",
                },
                {
                    "id": "canvas",
                    "label": "Publish Review Report",
                    "kind": "canvas",
                    "config": {"kind": "markdown", "title": "PR & Diff Review", "content": "{{prev.output}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
            ],
        },
        {
            "id": "tpl_deep_research_canvas",
            "name": "Deep Tech Research → Canvas",
            "description": "Researches a technical topic, synthesizes architecture trade-offs, and renders an interactive Canvas brief.",
            "tags": ["research", "canvas"],
            "created_at": now,
            "updated_at": now,
            "nodes": [
                {
                    "id": "search",
                    "label": "Gather Sources",
                    "kind": "research",
                    "config": {"query": "{{input}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
                {
                    "id": "synthesize",
                    "label": "Synthesize Brief",
                    "kind": "prompt",
                    "config": {
                        "prompt": "Create a thorough, citation-backed technical brief on: {{input}}\n\nGathered Material:\n{{steps.search.output}}"
                    },
                    "if_contains": "",
                    "on_error": "stop",
                },
                {
                    "id": "publish",
                    "label": "Render to Canvas",
                    "kind": "canvas",
                    "config": {"kind": "markdown", "title": "Research Brief: {{input}}", "content": "{{prev.output}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
            ],
        },
        {
            "id": "tpl_test_fix_pipeline",
            "name": "Test-Fix Verification Pipeline",
            "description": "Runs pytest in the active workspace, diagnoses failures conditionally, and notifies on completion.",
            "tags": ["testing", "ci"],
            "created_at": now,
            "updated_at": now,
            "nodes": [
                {
                    "id": "run_tests",
                    "label": "Run Pytest",
                    "kind": "shell",
                    "config": {"command": "pytest -q --tb=short {{input}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
                {
                    "id": "diagnose",
                    "label": "Diagnose Failures",
                    "kind": "prompt",
                    "config": {
                        "prompt": "Analyze these pytest failures and propose exact minimal fixes:\n\n{{steps.run_tests.output}}"
                    },
                    "if_contains": "FAILED",
                    "on_error": "continue",
                },
                {
                    "id": "notify",
                    "label": "Notify Result",
                    "kind": "notify",
                    "config": {"title": "Test-Fix Pipeline", "message": "{{prev.output}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
            ],
        },
        {
            "id": "tpl_workspace_docs_digest",
            "name": "Workspace Docs Digest",
            "description": "Scans workspace structure with Python, summarizes key modules and docs, and publishes a quick-start Canvas.",
            "tags": ["docs", "onboarding"],
            "created_at": now,
            "updated_at": now,
            "nodes": [
                {
                    "id": "scan",
                    "label": "Scan Workspace Tree",
                    "kind": "python",
                    "config": {
                        "code": (
                            "import pathlib\n"
                            "root = pathlib.Path(r'{{workspace}}' or '.')\n"
                            "files = sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() and '.git' not in p.parts and 'node_modules' not in p.parts)[:80]\n"
                            "print('\\n'.join(files))"
                        )
                    },
                    "if_contains": "",
                    "on_error": "stop",
                },
                {
                    "id": "digest",
                    "label": "Generate Architecture Digest",
                    "kind": "prompt",
                    "config": {
                        "prompt": "Summarize the architecture and entry points for workspace {{workspace}} based on these files:\n\n{{steps.scan.output}}"
                    },
                    "if_contains": "",
                    "on_error": "stop",
                },
                {
                    "id": "publish_doc",
                    "label": "Publish Digest",
                    "kind": "canvas",
                    "config": {"kind": "markdown", "title": "Workspace Digest", "content": "{{prev.output}}"},
                    "if_contains": "",
                    "on_error": "continue",
                },
            ],
        },
    ]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _interpolate_string(text: str, *, initial_input: str, prev_output: str, step_outputs: Mapping[str, str], workspace: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key == "input":
            return initial_input
        if key == "prev.output":
            return prev_output
        if key == "workspace":
            return workspace
        if key.startswith("steps.") and key.endswith(".output"):
            node_id = key[len("steps.") : -len(".output")]
            return str(step_outputs.get(node_id, ""))
        return match.group(0)

    return _TEMPLATE_VAR_RE.sub(_repl, text)


def _interpolate_value(val: Any, *, initial_input: str, prev_output: str, step_outputs: Mapping[str, str], workspace: str) -> Any:
    if isinstance(val, str):
        return _interpolate_string(val, initial_input=initial_input, prev_output=prev_output, step_outputs=step_outputs, workspace=workspace)
    if isinstance(val, list):
        return [_interpolate_value(v, initial_input=initial_input, prev_output=prev_output, step_outputs=step_outputs, workspace=workspace) for v in val]
    if isinstance(val, Mapping):
        return {str(k): _interpolate_value(v, initial_input=initial_input, prev_output=prev_output, step_outputs=step_outputs, workspace=workspace) for k, v in val.items()}
    return val


def _hidden_flags() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class WorkflowEngine:
    """Persisted multi-step visual workflow pipeline engine with template interpolation and live EventBus progress."""

    def __init__(
        self,
        *,
        workflows_path: Path | str = DEFAULT_WORKFLOWS_PATH,
        runs_path: Path | str = DEFAULT_WORKFLOW_RUNS_PATH,
        bus: Any = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        state: Any = None,
        prompt_runner: PromptRunnerFn | None = None,
        tool_runner: ToolRunnerFn | None = None,
        max_runs: int = 80,
        enable_window_synapse: bool = True,
    ) -> None:
        self._workflows_path = Path(workflows_path)
        self._runs_path = Path(runs_path)
        self._bus = bus
        self._brain = brain
        self._registry = registry
        self._state = state
        self._prompt_runner = prompt_runner
        self._tool_runner = tool_runner
        self._max_runs = max(10, int(max_runs))
        self._workflows: dict[str, WorkflowDefinition] = {}
        self._runs: list[dict[str, Any]] = []
        self._enable_window_synapse = bool(enable_window_synapse)
        self._win32_window_synapse: Any = None
        self._load_or_seed()
        if self._enable_window_synapse:
            self._attach_window_snapshot_hook()

    async def _dispatch_window_match(
        self,
        match: Any,
        bound_node: WorkflowNode | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = match.trigger
        rendered_input = str(match.rendered_input or "")
        tid = f"win32:{spec.trigger_id}"
        if bound_node is not None:
            return await self.run_node(
                bound_node,
                initial_input=rendered_input,
                thread_id=tid,
                workflow_id=spec.workflow_id or f"win32_node_{spec.trigger_id}",
                workflow_name=f"Window Trigger: {spec.trigger_id}",
            )
        if spec.node_id:
            wf = self.get_workflow(spec.workflow_id)
            target = next(
                (n for n in (wf or {}).get("nodes", ()) if isinstance(n, Mapping) and n.get("id") == spec.node_id),
                None,
            )
            if target is not None:
                return await self.run_node(
                    target,
                    initial_input=rendered_input,
                    thread_id=tid,
                    workflow_id=spec.workflow_id,
                    workflow_name=str((wf or {}).get("name") or spec.workflow_id),
                )
        return await self.run_workflow(spec.workflow_id, initial_input=rendered_input, thread_id=tid)

    def _attach_window_snapshot_hook(self) -> Any:
        from core.synapses import win32_window_workflows_synapse

        if self._win32_window_synapse is not None:
            self.detach_window_snapshot_hook()
        self._win32_window_synapse = win32_window_workflows_synapse.register_snapshot_hook(
            self, bus=self._bus, on_match=self._dispatch_window_match
        )
        return self._win32_window_synapse

    def detach_window_snapshot_hook(self) -> None:
        if self._win32_window_synapse is not None:
            self._win32_window_synapse.detach()
            self._win32_window_synapse = None

    def register_window_trigger(
        self,
        *,
        trigger_id: str,
        workflow_id: str = "",
        node: WorkflowNode | Mapping[str, Any] | None = None,
        node_id: str = "",
        event_kind: str = "fullscreen_enter",
        process_pattern: str = "",
        title_pattern: str = "",
        class_pattern: str = "",
        primary_monitor_only: bool = False,
        cooldown_s: float = 5.0,
        input_template: str = "",
    ) -> dict[str, Any]:
        from core.synapses.win32_window_workflows_synapse import WindowTriggerSpec

        synapse = self._win32_window_synapse or self._attach_window_snapshot_hook()
        wf_node = WorkflowNode.from_dict(node) if isinstance(node, Mapping) else node
        spec = WindowTriggerSpec(
            trigger_id=trigger_id,
            workflow_id=workflow_id,
            node_id=node_id or (wf_node.id if wf_node is not None else ""),
            event_kind=event_kind,
            process_pattern=process_pattern,
            title_pattern=title_pattern,
            class_pattern=class_pattern,
            primary_monitor_only=primary_monitor_only,
            cooldown_s=cooldown_s,
            input_template=input_template,
        )
        synapse.register_trigger(spec, node=wf_node)
        return spec.to_dict()

    def _load_or_seed(self) -> None:
        if self._workflows_path.is_file():
            try:
                raw = json.loads(self._workflows_path.read_text(encoding="utf-8"))
                items = raw if isinstance(raw, list) else (raw.get("workflows") if isinstance(raw, Mapping) else [])
                for item in items or []:
                    if isinstance(item, Mapping):
                        try:
                            wf = WorkflowDefinition.from_dict(item)
                            self._workflows[wf.id] = wf
                        except Exception:
                            logger.warning(
                                "Skipping invalid workflow entry in %s",
                                self._workflows_path,
                                exc_info=True,
                            )
            except Exception:
                logger.warning("Failed reading %s; reseeding starter workflows", self._workflows_path, exc_info=True)
        if not self._workflows:
            for tpl in _build_starter_templates():
                wf = WorkflowDefinition.from_dict(tpl)
                self._workflows[wf.id] = wf
            self._persist_workflows()

        if self._runs_path.is_file():
            try:
                raw_runs = json.loads(self._runs_path.read_text(encoding="utf-8"))
                if isinstance(raw_runs, list):
                    self._runs = [dict(r) for r in raw_runs if isinstance(r, Mapping)][-self._max_runs :]
            except Exception:
                self._runs = []

    def _persist_workflows(self) -> None:
        ordered = sorted(self._workflows.values(), key=lambda w: w.created_at)
        _write_json_atomic(self._workflows_path, [w.to_dict() for w in ordered])

    def _persist_runs(self) -> None:
        _write_json_atomic(self._runs_path, self._runs[-self._max_runs :])

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="workflows", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def list_workflows(self) -> list[dict[str, Any]]:
        ordered = sorted(self._workflows.values(), key=lambda w: w.updated_at, reverse=True)
        return [w.to_dict() for w in ordered]

    def get_workflow(self, wf_id: str) -> dict[str, Any] | None:
        wf = self._workflows.get(str(wf_id or "").strip())
        return wf.to_dict() if wf is not None else None

    def save_workflow(self, data: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(data)
        existing_id = str(payload.get("id") or "").strip()
        if existing_id and existing_id in self._workflows:
            payload.setdefault("created_at", self._workflows[existing_id].created_at)
        payload["updated_at"] = time.time()
        wf = WorkflowDefinition.from_dict(payload)
        self._workflows[wf.id] = wf
        self._persist_workflows()
        return wf.to_dict()

    def delete_workflow(self, wf_id: str) -> bool:
        key = str(wf_id or "").strip()
        if key not in self._workflows:
            return False
        self._workflows.pop(key, None)
        self._persist_workflows()
        return True

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        lim = _parse_positive_int(limit, name="limit")
        return list(reversed(self._runs[-lim:]))

    async def _run_shell_node(self, cfg: Mapping[str, Any], *, workspace_path: str) -> tuple[bool, str]:
        command = str(cfg.get("command") or "").strip()
        if not command:
            return False, "Shell node missing command."
        blocked, reason = is_catastrophic_command(command)
        if blocked:
            return False, f"Blocked catastrophic shell command: {reason}"
        try:
            timeout_s = _parse_timeout_s(cfg.get("timeout_s"), default=120.0)
        except ValueError as exc:
            return False, str(exc)
        cwd = _resolve_node_cwd(cfg.get("cwd"), workspace_path)
        argv = _build_shell_argv(command)

        def _exec() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                **_hidden_flags(),
            )

        proc = await asyncio.to_thread(_exec)
        combined = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p).strip()
        return proc.returncode == 0, combined or f"(exit code {proc.returncode})"

    async def _run_python_node(self, cfg: Mapping[str, Any], *, workspace_path: str) -> tuple[bool, str]:
        code = str(cfg.get("code") or "").strip()
        if not code:
            return False, "Python node missing code."
        try:
            timeout_s = _parse_timeout_s(cfg.get("timeout_s"), default=120.0)
        except ValueError as exc:
            return False, str(exc)
        cwd = _resolve_node_cwd(cfg.get("cwd"), workspace_path)

        def _exec() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-c", code],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                **_hidden_flags(),
            )

        proc = await asyncio.to_thread(_exec)
        combined = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p).strip()
        return proc.returncode == 0, combined or f"(exit code {proc.returncode})"

    async def _run_prompt_node(
        self,
        cfg: Mapping[str, Any],
        *,
        workspace_path: str,
        thread_id: str,
        run_id: str,
    ) -> tuple[bool, str]:
        prompt = str(cfg.get("prompt") or "").strip()
        if not prompt:
            return False, "Prompt node missing prompt text."
        if self._prompt_runner is not None:
            out = await self._prompt_runner(prompt, dict(cfg))
            return True, str(out or "")
        if self._brain is not None:
            from core.brain import BrainContext

            bctx = BrainContext(
                surface="chat_window",
                thread_id=f"wf_{run_id}",
                workspace_path=workspace_path,
                effort_override=str(cfg.get("effort") or ""),
            )
            if self._registry is not None and bool(cfg.get("allow_tools", False)):
                tctx = ToolContext(
                    state=self._state,
                    brain=self._brain,
                    bus=self._bus,
                    registry=self._registry,
                    active_workspace_path=workspace_path,
                    thread_id=thread_id,
                )
                resp = await self._brain.respond_with_tools(
                    prompt,
                    context=bctx,
                    registry=self._registry,
                    tool_ctx=tctx,
                    mode="tutor",
                    is_user_reply=False,
                    is_worker=True,
                )
            else:
                resp = await self._brain.respond(prompt, context=bctx, mode="tutor", is_user_reply=False)
            if getattr(resp, "error", ""):
                return False, str(resp.error)
            return True, str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")).strip()
        return False, "No HybridBrain or prompt_runner configured."

    async def _run_tool_node(self, kind: str, cfg: Mapping[str, Any], *, workspace_path: str, thread_id: str) -> tuple[bool, str]:
        tool_name = str(cfg.get("tool_name") or ("web_fetch" if kind == "web_fetch" else "web_search")).strip()
        tool_args = dict(cfg)
        tool_args.pop("tool_name", None)
        if self._tool_runner is not None:
            out = await self._tool_runner(tool_name, tool_args)
            return True, str(out or "")
        if self._registry is not None:
            if self._registry.get(tool_name) is None and kind == "research" and self._registry.get("knowledge_search") is not None:
                tool_name = "knowledge_search"
            if self._registry.get(tool_name) is not None:
                tctx = ToolContext(
                    state=self._state,
                    brain=self._brain,
                    bus=self._bus,
                    registry=self._registry,
                    active_workspace_path=workspace_path,
                    thread_id=thread_id,
                )
                res = await self._registry.execute(tool_name, tool_args, tctx, approved=True, scope="worker")
                return bool(res.ok), str(res.output or "")
        return False, f"Tool {tool_name!r} unavailable for {kind} node."

    async def run_node(
        self,
        node: WorkflowNode | Mapping[str, Any],
        *,
        initial_input: str = "",
        workspace_path: str | None = None,
        thread_id: str = "default",
        workflow_id: str = "",
        workflow_name: str = "",
    ) -> dict[str, Any]:
        if self._win32_window_synapse is not None:
            self._win32_window_synapse.bind_loop(asyncio.get_running_loop())
        elif self._enable_window_synapse:
            self._attach_window_snapshot_hook()
        wf_node = WorkflowNode.from_dict(node) if isinstance(node, Mapping) else node
        wf = WorkflowDefinition(
            id=workflow_id or f"node_{wf_node.id}",
            name=workflow_name or wf_node.label,
            nodes=[wf_node],
        )
        return await self._execute_workflow_definition(
            wf,
            initial_input=initial_input,
            workspace_path=workspace_path,
            thread_id=thread_id,
        )

    async def run_workflow(
        self,
        wf_id: str,
        *,
        initial_input: str = "",
        workspace_path: str | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        if self._win32_window_synapse is not None:
            self._win32_window_synapse.bind_loop(asyncio.get_running_loop())
        elif self._enable_window_synapse:
            self._attach_window_snapshot_hook()
        wf = self._workflows.get(str(wf_id or "").strip())
        if wf is None:
            return {"ok": False, "error": f"Unknown workflow: {wf_id}"}
        return await self._execute_workflow_definition(
            wf,
            initial_input=initial_input,
            workspace_path=workspace_path,
            thread_id=thread_id,
        )

    async def _execute_workflow_definition(
        self,
        wf: WorkflowDefinition,
        *,
        initial_input: str = "",
        workspace_path: str | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:

        run_id = f"wfrun_{uuid.uuid4().hex[:8]}"
        eff_ws = str(workspace_path or (getattr(self._state, "active_workspace_path", "") if self._state else "") or "").strip()
        eff_tid = str(thread_id or "default").strip() or "default"
        started_at = time.time()

        step_records: list[dict[str, Any]] = [
            {
                "node_id": n.id,
                "label": n.label,
                "kind": n.kind,
                "status": "pending",
                "output": "",
                "output_preview": "",
                "error": "",
                "duration_ms": 0,
            }
            for n in wf.nodes
        ]
        step_outputs: dict[str, str] = {}
        prev_output = str(initial_input or "")
        run_status = "completed"
        run_error = ""

        for idx, node in enumerate(wf.nodes):
            rec = step_records[idx]
            if node.if_contains and node.if_contains not in prev_output:
                rec["status"] = "skipped"
                rec["output_preview"] = f"Skipped (previous output did not contain {node.if_contains!r})"
                step_outputs[node.id] = ""
                self._emit(
                    "workflow.run.progress",
                    {
                        "run_id": run_id,
                        "workflow_id": wf.id,
                        "workflow_name": wf.name,
                        "thread_id": eff_tid,
                        "node_id": node.id,
                        "label": node.label,
                        "kind": node.kind,
                        "status": "skipped",
                        "output_preview": rec["output_preview"],
                        "duration_ms": 0,
                    },
                )
                continue

            rec["status"] = "running"
            self._emit(
                "workflow.run.progress",
                {
                    "run_id": run_id,
                    "workflow_id": wf.id,
                    "workflow_name": wf.name,
                    "thread_id": eff_tid,
                    "node_id": node.id,
                    "label": node.label,
                    "kind": node.kind,
                    "status": "running",
                    "output_preview": "",
                    "duration_ms": 0,
                },
            )
            t0 = time.monotonic()
            resolved_cfg = _interpolate_value(
                node.config,
                initial_input=str(initial_input or ""),
                prev_output=prev_output,
                step_outputs=step_outputs,
                workspace=eff_ws,
            )
            ok = False
            out_text = ""
            err_text = ""
            try:
                if node.kind == "shell":
                    ok, out_text = await self._run_shell_node(resolved_cfg, workspace_path=eff_ws)
                elif node.kind == "python":
                    ok, out_text = await self._run_python_node(resolved_cfg, workspace_path=eff_ws)
                elif node.kind == "prompt":
                    ok, out_text = await self._run_prompt_node(resolved_cfg, workspace_path=eff_ws, thread_id=eff_tid, run_id=run_id)
                elif node.kind in ("web_fetch", "research"):
                    ok, out_text = await self._run_tool_node(node.kind, resolved_cfg, workspace_path=eff_ws, thread_id=eff_tid)
                elif node.kind == "canvas":
                    art_payload = {
                        "id": f"wfart_{uuid.uuid4().hex[:8]}",
                        "thread_id": eff_tid,
                        "kind": str(resolved_cfg.get("kind") or "markdown"),
                        "title": str(resolved_cfg.get("title") or node.label),
                        "content": str(resolved_cfg.get("content") or prev_output),
                        "language": str(resolved_cfg.get("language") or ""),
                    }
                    self._emit("chat.artifact", art_payload, priority=Priority.HIGH)
                    ok = True
                    out_text = art_payload["content"]
                elif node.kind == "notify":
                    msg_text = str(resolved_cfg.get("message") or prev_output).strip()
                    title = str(resolved_cfg.get("title") or wf.name).strip()
                    self._emit(
                        "workflow.notify",
                        {"run_id": run_id, "workflow_id": wf.id, "thread_id": eff_tid, "title": title, "message": msg_text},
                        priority=Priority.HIGH,
                    )
                    self._emit(
                        "reaction.intent",
                        {"category": "workflow_notify", "text": f"{title}: {msg_text[:200]}", "pose": "copilot"},
                        priority=Priority.NORMAL,
                    )
                    ok = True
                    out_text = msg_text
                else:
                    err_text = f"Unsupported node kind: {node.kind}"
            except Exception as exc:
                ok = False
                err_text = f"{type(exc).__name__}: {exc}"

            dur_ms = int((time.monotonic() - t0) * 1000)
            rec["duration_ms"] = dur_ms
            if ok:
                rec["status"] = "completed"
                rec["output"] = out_text
                rec["output_preview"] = out_text[:280]
                step_outputs[node.id] = out_text
                prev_output = out_text
            else:
                rec["status"] = "failed"
                rec["error"] = err_text or out_text or "Step failed"
                rec["output"] = out_text
                rec["output_preview"] = (rec["error"] or out_text)[:280]
                step_outputs[node.id] = out_text or rec["error"]
                if node.on_error == "continue":
                    prev_output = out_text or rec["error"]

            self._emit(
                "workflow.run.progress",
                {
                    "run_id": run_id,
                    "workflow_id": wf.id,
                    "workflow_name": wf.name,
                    "thread_id": eff_tid,
                    "node_id": node.id,
                    "label": node.label,
                    "kind": node.kind,
                    "status": rec["status"],
                    "output_preview": rec["output_preview"],
                    "error": rec["error"],
                    "duration_ms": dur_ms,
                },
            )
            if not ok and node.on_error != "continue":
                run_status = "failed"
                run_error = f"Node {node.id!r} failed: {rec['error']}"
                break

        run_record = {
            "ok": run_status == "completed",
            "id": run_id,
            "workflow_id": wf.id,
            "workflow_name": wf.name,
            "thread_id": eff_tid,
            "workspace_path": eff_ws,
            "initial_input": str(initial_input or ""),
            "status": run_status,
            "error": run_error,
            "final_output": prev_output,
            "steps": step_records,
            "started_at": started_at,
            "finished_at": time.time(),
            "duration_ms": int((time.time() - started_at) * 1000),
        }
        self._runs.append(run_record)
        self._runs = self._runs[-self._max_runs :]
        self._persist_runs()
        self._emit("workflow.run.finished", run_record, priority=Priority.HIGH)
        return run_record


def register_workflow_tools(registry: ToolRegistry, engine: WorkflowEngine | None = None) -> None:
    """Register `workflow_manage` (`list|create|update|delete|run|runs`) on `ToolRegistry`."""
    if registry is None:
        raise ValueError("registry must not be None")

    def _resolve_engine(ctx: ToolContext) -> WorkflowEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "workflow_engine", None)
            if isinstance(cand, WorkflowEngine):
                return cand
        return None

    async def _handle_workflow_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        eng = _resolve_engine(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "WorkflowEngine unavailable."}), summary="workflows unavailable")
        action = str(safe_args.get("action") or "list").strip().lower()
        if action == "list":
            items = eng.list_workflows()
            return ToolResult(ok=True, output=json.dumps({"ok": True, "workflows": items}, ensure_ascii=False), summary=f"{len(items)} workflows")
        if action == "runs":
            raw_limit = safe_args.get("limit")
            if raw_limit is None:
                limit = 20
            else:
                try:
                    limit = _parse_positive_int(raw_limit, name="limit")
                except ValueError as exc:
                    return ToolResult(
                        ok=False,
                        output=json.dumps({"ok": False, "error": str(exc)}),
                        summary="invalid limit",
                    )
            runs = eng.list_runs(limit=limit)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "runs": runs}, ensure_ascii=False), summary=f"{len(runs)} workflow runs")
        if action in ("create", "update"):
            wf_data = safe_args.get("workflow") if isinstance(safe_args.get("workflow"), Mapping) else {}
            merged = dict(wf_data)
            for k in ("id", "name", "description", "nodes", "tags"):
                if k in safe_args and safe_args[k] is not None:
                    merged[k] = safe_args[k]
            if action == "update" and not merged.get("id"):
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "id is required for update."}), summary="missing id")
            try:
                saved = eng.save_workflow(merged)
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid workflow")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "workflow": saved}, ensure_ascii=False), summary=f"saved {saved['id']}")
        if action == "delete":
            wf_id = str(safe_args.get("workflow_id") or safe_args.get("id") or "").strip()
            ok = eng.delete_workflow(wf_id)
            return ToolResult(ok=ok, output=json.dumps({"ok": ok, "workflow_id": wf_id}), summary=f"delete {wf_id}: {ok}")
        if action == "run":
            wf_id = str(safe_args.get("workflow_id") or safe_args.get("id") or "").strip()
            res = await eng.run_workflow(
                wf_id,
                initial_input=str(safe_args.get("input") or safe_args.get("initial_input") or ""),
                workspace_path=str(safe_args.get("workspace_path") or ctx.active_workspace_path or ""),
                thread_id=ctx.thread_id,
            )
            return ToolResult(
                ok=bool(res.get("ok")),
                output=json.dumps(res, ensure_ascii=False),
                summary=f"workflow {wf_id}: {res.get('status', 'error')}",
            )
        if action == "window_triggers":
            syn = eng._win32_window_synapse
            trigs = syn.list_triggers() if syn is not None else []
            return ToolResult(ok=True, output=json.dumps({"ok": True, "triggers": trigs}, ensure_ascii=False), summary=f"{len(trigs)} window triggers")
        if action == "register_trigger":
            tid = str(safe_args.get("trigger_id") or "").strip()
            wf_id = str(safe_args.get("workflow_id") or safe_args.get("id") or "").strip()
            if not tid or not wf_id:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "trigger_id and workflow_id are required."}), summary="missing trigger args")
            try:
                spec = eng.register_window_trigger(
                    trigger_id=tid,
                    workflow_id=wf_id,
                    event_kind=str(safe_args.get("event_kind") or "fullscreen_enter"),
                    process_pattern=str(safe_args.get("process_pattern") or ""),
                    title_pattern=str(safe_args.get("title_pattern") or ""),
                )
            except ValueError as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid trigger")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "trigger": spec}, ensure_ascii=False), summary=f"registered {tid}")
        if action == "unregister_trigger":
            tid = str(safe_args.get("trigger_id") or "").strip()
            syn = eng._win32_window_synapse
            ok = syn.unregister_trigger(tid) if (syn is not None and tid) else False
            return ToolResult(ok=ok, output=json.dumps({"ok": ok, "trigger_id": tid}), summary=f"unregister {tid}: {ok}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="invalid action")

    def _tier_resolver(args: dict[str, Any]) -> ToolTier:
        act = str((args or {}).get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "runs") else ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="workflow_manage",
            description=(
                "List, create, update, delete, inspect runs of, or execute multi-step visual workflow pipelines "
                "(prompt, shell, python, web_fetch, research, canvas, notify nodes with {{input}}, {{prev.output}}, {{steps.<id>.output}} interpolation)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "create", "update", "delete", "run", "runs"]},
                    "workflow_id": {"type": "string", "description": "Workflow ID for update/delete/run."},
                    "name": {"type": "string", "description": "Workflow name for create/update."},
                    "description": {"type": "string", "description": "Workflow description."},
                    "nodes": {"type": "array", "items": {"type": "object"}, "description": "Ordered list of WorkflowNode dicts."},
                    "workflow": {"type": "object", "description": "Full workflow object (alternative to flat fields)."},
                    "input": {"type": "string", "description": "Initial {{input}} value when running a workflow."},
                    "workspace_path": {"type": "string", "description": "Optional workspace path override."},
                    "limit": {"type": "integer", "description": "Max run history entries for action='runs'."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_tier_resolver,
            handler=_handle_workflow_manage,
            source="builtin",
            worker_allowed=True,
        )
    )
