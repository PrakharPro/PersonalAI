from __future__ import annotations

import asyncio
from collections.abc import Mapping
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.ouroboros")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUROBOROS_PATH = PROJECT_ROOT / "data" / "ouroboros_cycles.json"

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_PARAM_TOKEN_RE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_-]{0,47})\}\}")
_TOOL_CALL_STEP_RE = re.compile(
    r"^\s*(?:(?:run|call|use|invoke)\s+)?`?([a-z][a-z0-9]*(?:_[a-z0-9]+)*)`?\((.*)\)\s*$",
    re.IGNORECASE,
)
_BARE_TOOL_STEP_RE = re.compile(r"^\s*`?([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`?\s*$")
_SHELL_TOOLS: frozenset[str] = frozenset(
    {"shell_exec", "run_command", "terminal_exec", "bash", "powershell"}
)
_SHELL_INTERPRETERS: frozenset[str] = frozenset({"python", "python3", "py", "node", "npx", "uv"})
_PROSE_SLOT_RE = re.compile(
    r"(?P<url>https?://\S+)"
    r"|(?P<quoted>\"[^\"]+\"|'[^']+')"
    r"|(?P<path>(?:[A-Za-z]:\\|(?:\.{1,2}[/\\])?[\w.-]+[/\\])[\w./\\-]+|[\w.-]+\.(?:py|ts|tsx|js|jsx|json|md|yaml|yml|toml|sql|txt))"
)
_TRAILING_PREPS: frozenset[str] = frozenset({"in", "for", "on", "of", "at", "to", "with", "from", "by", "and"})
_EPHEMERAL_INTERNAL_PLAYBOOK_RE = re.compile(
    r"(?:\b(?:mtg|bb|ov|run|trial|cmp|bill|law|edict|disp|aud|prop|act)[-_][0-9a-f]{4,}\b"
    r"|\bexecute\s+accord\b"
    r"|\bobjective\s*:\s*audit\b"
    r"|\blockdown\s+l-?\d"
    r"|\bby\s+order\s+of\s+the\s+heavenly\s+principles\b"
    r"|\bpolitical\s+escalation\b"
    r"|\bautonomous\s+shade\b"
    r"|</?shade-"
    r"|\bbackground\s+agent\s+task\b"
    r"|\bcuriosity\s+wondering\b"
    r"|\bcrown\s+charter\b"
    r"|\bveto\s+override\b"
    r"|\bparliamentary\s+override\b"
    r"|\bstatutory\s+denominator\b)",
    re.IGNORECASE,
)


def _is_ephemeral_internal_playbook(title: str, trigger_pattern: str = "") -> bool:
    """Reject one-off meeting/audit/accord UUID playbooks from crystallizing into permanent skills."""
    blob = f"{title or ''} {trigger_pattern or ''}".strip()
    return bool(blob and _EPHEMERAL_INTERNAL_PLAYBOOK_RE.search(blob))


def _parse_playbook_steps(pb: Mapping[str, Any]) -> list[str]:
    raw_steps = pb.get("steps")
    if not isinstance(raw_steps, list):
        try:
            raw_steps = json.loads(str(pb.get("steps_json") or "[]"))
        except Exception:
            raw_steps = []
    return [str(s).strip() for s in raw_steps if str(s or "").strip()]


def _split_top_level_args(raw: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    depth = 0
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_quote is not None:
            buf.append(ch)
            if ch == "\\" and in_quote == '"' and i + 1 < n:
                buf.append(raw[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
                buf.append(ch)
            elif ch in ("(", "[", "{"):
                depth += 1
                buf.append(ch)
            elif ch in (")", "]", "}"):
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                tok = "".join(buf).strip()
                if tok:
                    items.append(tok)
                buf = []
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _strip_matching_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _extract_shell_verb(args: list[tuple[str, str]]) -> str:
    raw_cmd = ""
    for k, v in args:
        if k in ("command", "cmd", "arg1"):
            raw_cmd = v.strip()
            break
    if not raw_cmd:
        return ""
    tokens = raw_cmd.split()
    if not tokens:
        return ""
    first = Path(tokens[0].strip("\"'")).name.lower()
    for ext in (".exe", ".cmd", ".ps1", ".bat"):
        if first.endswith(ext):
            first = first[: -len(ext)]
    if first in _SHELL_INTERPRETERS and len(tokens) >= 2:
        if tokens[1] == "-m" and len(tokens) >= 3:
            return re.sub(r"[^a-z0-9_.-]+", "", tokens[2].lower())[:32]
        if first in ("npx", "uv") and len(tokens) >= 2:
            return re.sub(r"[^a-z0-9_.-]+", "", tokens[1].lower())[:32]
    return re.sub(r"[^a-z0-9_.-]+", "", first)[:32]


def _parse_step(step: str) -> dict[str, Any]:
    raw = str(step or "").strip()
    m_call = _TOOL_CALL_STEP_RE.match(raw)
    if m_call is not None:
        tool = m_call.group(1).strip().lower()
        # Distinguish genuine tool calls (snake_case or shell-known) from English phrases like "Run (fast)".
        if "_" in tool or tool in _SHELL_TOOLS:
            arg_str = m_call.group(2).strip()
            args: list[tuple[str, str]] = []
            if arg_str:
                for pos, tok in enumerate(_split_top_level_args(arg_str), start=1):
                    if "=" in tok:
                        eq_idx = tok.index("=")
                        cand_k = tok[:eq_idx].strip()
                        if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", cand_k):
                            args.append((cand_k, _strip_matching_quotes(tok[eq_idx + 1 :])))
                            continue
                    args.append((f"arg{pos}", _strip_matching_quotes(tok)))
            verb = _extract_shell_verb(args) if tool in _SHELL_TOOLS else ""
            sig = f"{tool}[{verb}]" if verb else tool
            return {"kind": "tool", "tool": tool, "args": args, "raw": raw, "sig": sig}

    m_bare = _BARE_TOOL_STEP_RE.match(raw)
    if m_bare is not None:
        tool = m_bare.group(1).strip().lower()
        return {"kind": "tool", "tool": tool, "args": [], "raw": raw, "sig": tool}

    slots: list[dict[str, Any]] = []
    norm_parts: list[str] = []
    last_end = 0
    for sm in _PROSE_SLOT_RE.finditer(raw):
        norm_parts.append(raw[last_end : sm.start()])
        if sm.group("url") is not None:
            skind = "url"
        elif sm.group("quoted") is not None:
            skind = "val"
        else:
            skind = "path"
        norm_parts.append(f"<{skind}>")
        slots.append({"kind": skind, "value": sm.group(0), "start": sm.start(), "end": sm.end()})
        last_end = sm.end()
    norm_parts.append(raw[last_end:])
    norm_text = re.sub(r"\s+", " ", "".join(norm_parts).strip().lower())
    return {"kind": "prose", "raw": raw, "slots": slots, "sig": f"prose:{norm_text}"}


def _workflow_signature(parsed_steps: list[dict[str, Any]]) -> str:
    full = " -> ".join(s["sig"] for s in parsed_steps)
    if len(full) > 160:
        digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:12]
        return f"{full[:140]}#{digest}"
    return full


def _sanitize_param_base(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_]+", "_", str(name or "").strip().lower()).strip("_")
    if not clean or clean[0].isdigit():
        clean = f"param_{clean}" if clean else "target"
    return clean[:32]


def _common_token_prefix(values: list[str]) -> str:
    split_vals = [v.split() for v in values]
    if not split_vals or any(not sv for sv in split_vals):
        return ""
    prefix: list[str] = []
    for parts in zip(*split_vals):
        if len(set(parts)) == 1:
            prefix.append(parts[0])
        else:
            break
    if not prefix or len(prefix) >= min(len(sv) for sv in split_vals):
        return ""
    return " ".join(prefix)


def _format_tool_arg_value(val: str) -> str:
    if _PARAM_TOKEN_RE.fullmatch(val):
        return val
    if any(ch.isspace() for ch in val) or "," in val:
        return json.dumps(val, ensure_ascii=False)
    return val


def _parameterize_cluster(
    members: list[dict[str, Any]],
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Compile normalized step lines and extract reusable `{{param}}` placeholders across a playbook cluster."""
    num_steps = len(members[0]["parsed_steps"])
    value_vec_to_param: dict[tuple[str, ...], str] = {}
    ordered_params: list[str] = []
    used_names: set[str] = set()
    param_examples: dict[str, list[str]] = {}

    def _register_param(base_name: str, values: list[str]) -> str:
        vec = tuple(values)
        if vec in value_vec_to_param:
            return value_vec_to_param[vec]
        base = _sanitize_param_base(base_name)
        cand = base
        idx = 2
        while cand in used_names:
            cand = f"{base}_{idx}"
            idx += 1
        used_names.add(cand)
        value_vec_to_param[vec] = cand
        ordered_params.append(cand)
        examples: list[str] = []
        for v in values:
            sv = _strip_matching_quotes(str(v).strip())
            if sv and sv not in examples:
                examples.append(sv)
        param_examples[cand] = examples[:4]
        return cand

    def _track_literal_params(text: str) -> None:
        for pm in _PARAM_TOKEN_RE.finditer(text):
            pname = pm.group(1)
            if pname not in used_names:
                used_names.add(pname)
                ordered_params.append(pname)
                param_examples.setdefault(pname, [])

    compiled_steps: list[str] = []
    for s_idx in range(num_steps):
        step_variants = [m["parsed_steps"][s_idx] for m in members]
        lead = step_variants[0]
        if lead["kind"] == "tool":
            tool_name = lead["tool"]
            arg_keys: list[str] = []
            for sv in step_variants:
                for ak, _av in sv["args"]:
                    if ak not in arg_keys:
                        arg_keys.append(ak)
            if not arg_keys:
                compiled_steps.append(f"`{tool_name}`")
                continue
            rendered_args: list[str] = []
            for ak in arg_keys:
                vals = [dict(sv["args"]).get(ak, "") for sv in step_variants]
                unique_vals = list(dict.fromkeys(vals))
                if len(unique_vals) == 1:
                    lit = unique_vals[0]
                    _track_literal_params(lit)
                    rendered_args.append(f"{ak}={_format_tool_arg_value(lit)}")
                elif ak in ("command", "cmd"):
                    prefix = _common_token_prefix(vals)
                    if prefix:
                        tails = [v[len(prefix) :].strip() for v in vals]
                        pname = _register_param("target", tails)
                        rendered_args.append(f"{ak}={json.dumps(f'{prefix} {{{{{pname}}}}}', ensure_ascii=False)}")
                    else:
                        pname = _register_param(ak, vals)
                        rendered_args.append(f"{ak}={{{{{pname}}}}}")
                else:
                    pname = _register_param(ak, vals)
                    rendered_args.append(f"{ak}={{{{{pname}}}}}")
            compiled_steps.append(f"`{tool_name}({', '.join(rendered_args)})`")
        else:
            raw0 = lead["raw"]
            if len(members) == 1:
                _track_literal_params(raw0)
                compiled_steps.append(raw0)
                continue
            slot_lists = [sv.get("slots") or [] for sv in step_variants]
            min_slots = min(len(sl) for sl in slot_lists)
            if min_slots == 0:
                compiled_steps.append(raw0)
                continue
            pieces: list[str] = []
            cursor = 0
            for slot_i in range(min_slots):
                slot0 = slot_lists[0][slot_i]
                pieces.append(raw0[cursor : slot0["start"]])
                vals = [sl[slot_i]["value"] for sl in slot_lists]
                if len(set(vals)) > 1:
                    skind = slot0["kind"]
                    base = "file_path" if skind == "path" else ("url" if skind == "url" else "target")
                    pname = _register_param(base, vals)
                    pieces.append(f"{{{{{pname}}}}}")
                else:
                    pieces.append(slot0["value"])
                cursor = slot0["end"]
            pieces.append(raw0[cursor:])
            compiled_steps.append("".join(pieces))

    return compiled_steps, ordered_params, param_examples


def _derive_cluster_title(
    members: list[dict[str, Any]],
    param_examples: dict[str, list[str]],
    parsed_steps: list[dict[str, Any]],
) -> str:
    if len(members) == 1:
        return members[0]["title"]

    varying_vals: set[str] = set()
    for ex_list in param_examples.values():
        for ex in ex_list:
            low = ex.strip().lower()
            if low:
                varying_vals.add(low)
                varying_vals.add(Path(low).name)
                varying_vals.add(Path(low).stem)

    title_words = [m["title"].split() for m in members]
    common_prefix: list[str] = []
    for col in zip(*title_words):
        if len({w.lower() for w in col}) == 1:
            if col[0].lower().strip(".,:;") in varying_vals:
                break
            common_prefix.append(col[0])
        else:
            break
    while common_prefix and common_prefix[-1].lower().strip(".,:;") in _TRAILING_PREPS:
        common_prefix.pop()
    if len(common_prefix) >= 2:
        return " ".join(common_prefix)[:80]

    # Fallback: strip varying values from lead title or join tool names.
    lead_words = [w for w in members[0]["title"].split() if w.lower().strip(".,:;") not in varying_vals]
    while lead_words and lead_words[-1].lower().strip(".,:;") in _TRAILING_PREPS:
        lead_words.pop()
    if len(lead_words) >= 2:
        return " ".join(lead_words)[:80]

    tool_names = [s["tool"] for s in parsed_steps if s.get("kind") == "tool" and s.get("tool")]
    if tool_names:
        return " -> ".join(dict.fromkeys(tool_names))[:80]
    return members[0]["title"][:80]


def _merge_cluster_triggers(
    members: list[dict[str, Any]],
    title: str,
    slug: str,
    param_examples: dict[str, list[str]],
) -> list[str]:
    varying_vals = {ex.strip().lower() for exs in param_examples.values() for ex in exs if ex.strip()}
    out: list[str] = []
    seen: set[str] = set()
    for m in members:
        trig_raw = str(m.get("trigger_pattern") or "").strip()
        for part in trig_raw.split(","):
            t = part.strip()
            low = t.lower()
            if len(t) < 2 or not any(ch.isalnum() for ch in t):
                continue
            if _is_ephemeral_internal_playbook(t):
                continue
            if low in varying_vals:
                continue
            if low not in seen:
                seen.add(low)
                out.append(t)
            if len(out) >= 6:
                return out
    if not out:
        fallback = title.strip().lower()
        if len(fallback) >= 2 and any(ch.isalnum() for ch in fallback):
            out.append(fallback)
            seen.add(fallback)
    slash_trig = f"/{slug}"
    if slash_trig not in seen and len(out) < 6:
        out.append(slash_trig)
    return out[:6]


def _build_run_prompt(title: str, slug: str, params: list[str]) -> str:
    if params:
        param_clause = ", ".join(f"{p}={{{{{p}}}}}" for p in params)
        return f"Run workflow /{slug} ({title}) with parameters: {param_clause}"
    return f"Run workflow /{slug} ({title}) following the verified SOP steps."


def _build_crystallized_instructions(
    *,
    title: str,
    summary_txt: str,
    total_runs: int,
    compiled_steps: list[str],
    params: list[str],
    param_examples: dict[str, list[str]],
    run_prompt: str,
) -> str:
    sections = [f"# {title}", "", summary_txt]
    if params:
        p_lines = ["", "## Parameters"]
        for p in params:
            ex = param_examples.get(p) or []
            ex_hint = f" (e.g., {', '.join(ex[:3])})" if ex else ""
            p_lines.append(f"- `{{{{{p}}}}}`{ex_hint}")
        sections.extend(p_lines)
    step_lines = "\n".join(f"{i}. {s}" for i, s in enumerate(compiled_steps, start=1))
    sections.extend(["", f"## Proven Steps (validated {total_runs}x)", step_lines])
    sections.extend(["", "## Quick Run", run_prompt])
    return "\n".join(sections).strip() + "\n"


def _call_sync_compat(fn: Any, **kwargs: Any) -> Any:
    """Invoke a sync callable passing only kwargs its signature accepts."""
    call_kwargs = dict(kwargs)
    try:
        params = inspect.signature(fn).parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            call_kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass
    return fn(**call_kwargs)


def _slugify(text: str) -> str:
    clean = _SLUG_RE.sub("-", str(text or "").strip().lower()).strip("-")
    return clean[:48] or "learned-sop"


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


async def _call_flexible(fn: Any, **kwargs: Any) -> Any:
    """Invoke sync or async callable with only the kwargs its signature accepts."""
    call_kwargs = dict(kwargs)
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            call_kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass
    if inspect.iscoroutinefunction(fn):
        return await fn(**call_kwargs)
    res = await asyncio.to_thread(fn, **call_kwargs)
    return await _maybe_await(res)


class OuroborosEngine:
    """Closed-Loop Self-Sustaining Metabolism & Evolution Daemon unifying Recall, Learning, Evolver, Skills, Immune & Sentinel."""

    def __init__(
        self,
        *,
        cycles_path: Path | str = DEFAULT_OUROBOROS_PATH,
        bus: Any = None,
        state: Any = None,
        brain: Any = None,
        recall_engine: Any = None,
        experience_engine: Any = None,
        indexer: Any = None,
        prompt_evolver: Any = None,
        telemetry_engine: Any = None,
        skill_manager: Any = None,
        immune_system: Any = None,
        sentinel: Any = None,
        memory_store: Any = None,
        tool_registry: Any = None,
        automation_engine: Any = None,
        foresight_engine: Any = None,
        simulation_arena: Any = None,
        repo_root: Path | str | None = None,
        cadence_s: float = 1800.0,
        enabled: bool = True,
        max_cycles: int = 40,
    ) -> None:
        self._cycles_path = Path(cycles_path)
        self._bus = bus
        self._state = state
        self._brain = brain
        self._recall_engine = recall_engine
        self._experience_engine = experience_engine
        self._indexer = indexer
        self._prompt_evolver = prompt_evolver
        self._telemetry_engine = telemetry_engine
        self._skill_manager = skill_manager
        self._immune_system = immune_system
        self._sentinel = sentinel
        self._memory_store = memory_store
        self._tool_registry = tool_registry
        self._automation_engine = automation_engine
        self._foresight_engine = foresight_engine
        self._simulation_arena = simulation_arena
        self._repo_root = Path(repo_root).resolve() if repo_root else PROJECT_ROOT
        self._cadence_s = max(30.0, float(cadence_s or 1800.0))
        self._enabled = bool(enabled)
        self._max_cycles = max(10, int(max_cycles))

        self._cycles: list[dict[str, Any]] = []
        self._cumulative: dict[str, int] = {
            "facts_linked": 0,
            "domains_evolved": 0,
            "skills_synthesized": 0,
            "shortcuts_registered": 0,
            "issues_healed": 0,
            "rollbacks_triggered": 0,
        }
        self._running_cycle = False
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._load()

    def _load(self) -> None:
        if not self._cycles_path.is_file():
            return
        try:
            raw = json.loads(self._cycles_path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                self._enabled = bool(raw.get("enabled", self._enabled))
                self._cadence_s = max(30.0, float(raw.get("cadence_s", self._cadence_s)))
                if isinstance(raw.get("cumulative"), Mapping):
                    for k in self._cumulative:
                        self._cumulative[k] = max(0, int(raw["cumulative"].get(k, 0) or 0))
                if isinstance(raw.get("cycles"), list):
                    self._cycles = [dict(c) for c in raw["cycles"] if isinstance(c, Mapping)][-self._max_cycles :]
            elif isinstance(raw, list):
                self._cycles = [dict(c) for c in raw if isinstance(c, Mapping)][-self._max_cycles :]
        except Exception:
            logger.warning("Failed loading Ouroboros cycles from %s", self._cycles_path, exc_info=True)

    def _persist(self) -> None:
        payload = {
            "enabled": self._enabled,
            "cadence_s": self._cadence_s,
            "cumulative": dict(self._cumulative),
            "cycles": self._cycles[-self._max_cycles :],
        }
        _write_json_atomic(self._cycles_path, payload)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="ouroboros", priority=priority)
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

    def _resolve(self, direct: Any, state_attr: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            return getattr(self._state, state_attr, None)
        return None

    def configure(self, *, enabled: bool | None = None, cadence_s: float | None = None) -> dict[str, Any]:
        if enabled is not None:
            self._enabled = bool(enabled)
        if cadence_s is not None:
            self._cadence_s = max(30.0, float(cadence_s))
        self._persist()
        self._wake_event.set()
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "running": self._running_cycle,
            "daemon_active": bool(self._task is not None and not self._task.done()),
            "cadence_s": self._cadence_s,
            "total_cycles": len(self._cycles),
            "last_cycle": self._cycles[-1] if self._cycles else None,
            "recent_cycles": list(reversed(self._cycles[-12:])),
            "cumulative": dict(self._cumulative),
        }

    async def run_cycle(
        self,
        *,
        trigger: str = "manual",
        workspace_path: str | None = None,
    ) -> dict[str, Any]:
        if self._running_cycle:
            return {"ok": False, "error": "An Ouroboros metabolism cycle is already running."}

        self._running_cycle = True
        cycle_id = f"ouro_{uuid.uuid4().hex[:8]}"
        started_at = time.time()
        t0 = time.monotonic()
        eff_ws = str(
            workspace_path
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if not eff_ws:
            core_dir = self._repo_root / "core"
            if core_dir.is_dir():
                eff_ws = str(core_dir)
            elif self._repo_root.is_dir():
                eff_ws = str(self._repo_root)

        recall = self._resolve(self._recall_engine, "recall_engine")
        exp = self._resolve(self._experience_engine, "experience_engine")
        indexer = self._resolve(self._indexer, "indexer")
        evolver = self._resolve(self._prompt_evolver, "prompt_evolver")
        telemetry = self._resolve(self._telemetry_engine, "telemetry_engine")
        skills = self._resolve(self._skill_manager, "skill_manager")
        immune = self._resolve(self._immune_system, "immune_system")
        sentinel = self._resolve(self._sentinel, "sentinel")
        memory_store = self._resolve(self._memory_store, "memory_store") or self._resolve(None, "memory")
        tool_registry = self._resolve(self._tool_registry, "tool_registry")
        automation_engine = self._resolve(self._automation_engine, "automation_engine")
        foresight_engine = self._resolve(self._foresight_engine, "foresight_engine")
        sim_arena = self._resolve(self._simulation_arena, "simulation_arena")

        phases: dict[str, dict[str, Any]] = {}
        facts_linked = 0
        domains_evolved: list[str] = []
        skills_synthesized: list[str] = []
        shortcuts_registered = 0
        issues_healed = 0
        rolled_back_domains: list[str] = []

        try:
            # ---------------------------------------------------------------
            # Phase 1: Digest & Consolidate
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "digest", "status": "running", "trigger": trigger})
            p1_t0 = time.monotonic()
            indexed_files = 0
            try:
                if recall is not None and exp is not None and hasattr(recall, "summarize_activity"):
                    summary = await asyncio.to_thread(recall.summarize_activity, 24.0)
                    top_apps = summary.get("top_apps") or []
                    for app_item in top_apps[:5]:
                        app_name = str(app_item.get("app") or app_item.get("name") or "").strip() if isinstance(app_item, Mapping) else str(app_item).strip()
                        if app_name:
                            exp.upsert_entity(app_name, kind="tool", description="Recurring active desktop application")
                            exp.link_entities("User Workspace", "uses_app", app_name, source_kind="project", target_kind="tool", evidence="Ouroboros 24h recall digest")
                            facts_linked += 1
                    top_domains = summary.get("top_domains") or []
                    for dom_item in top_domains[:4]:
                        dom_name = str(dom_item.get("domain") or dom_item.get("name") or "").strip() if isinstance(dom_item, Mapping) else str(dom_item).strip()
                        if dom_name:
                            exp.upsert_entity(dom_name, kind="service", description="Frequently visited documentation/web domain")
                            exp.link_entities("User Workspace", "references", dom_name, source_kind="project", target_kind="service", evidence="Ouroboros 24h recall digest")
                            facts_linked += 1

                if exp is not None and hasattr(exp, "list_fixes"):
                    fixes = exp.list_fixes(limit=12)
                    for fx in fixes[:5]:
                        tool_nm = str(fx.get("tool_name") or "").strip()
                        ws_sc = str(fx.get("workspace_scope") or "global").strip()
                        if tool_nm:
                            exp.link_entities(ws_sc, "learned_fix_for", tool_nm, source_kind="project", target_kind="tool", evidence=str(fx.get("error_signature", ""))[:120])
                            facts_linked += 1

                if exp is not None and memory_store is not None and hasattr(memory_store, "list_rsi_runs"):
                    try:
                        merged_runs = await asyncio.to_thread(memory_store.list_rsi_runs, status="merged", limit=5)
                        for mr in merged_runs or []:
                            r_title = str(mr.get("title") or mr.get("slug") or "").strip()
                            if r_title:
                                exp.link_entities(
                                    "Kiri Core",
                                    "evolved_via_rsi",
                                    r_title[:80],
                                    source_kind="project",
                                    target_kind="upgrade",
                                    evidence=f"RSI #{mr.get('id')} merged",
                                )
                                facts_linked += 1
                    except Exception:
                        pass

                if indexer is not None and eff_ws and Path(eff_ws).is_dir():
                    if hasattr(indexer, "index_root_async"):
                        idx_res = await indexer.index_root_async(eff_ws, kind="workspace", bus=self._bus)
                    elif hasattr(indexer, "index_root"):
                        idx_res = await asyncio.to_thread(indexer.index_root, eff_ws, kind="workspace", bus=self._bus)
                    else:
                        idx_res = {}
                    if isinstance(idx_res, Mapping):
                        indexed_files = int(idx_res.get("indexed_files", 0) or 0)

                user_twin = self._resolve(None, "user_twin")
                twin_rules_upserted = 0
                if user_twin is not None and hasattr(user_twin, "distill_behavioral_profile"):
                    try:
                        tw_res = await user_twin.distill_behavioral_profile(
                            recall_engine=recall,
                            memory_store=memory_store,
                            steward_engine=self._resolve(None, "steward_engine"),
                        )
                        if isinstance(tw_res, Mapping):
                            twin_rules_upserted = int(tw_res.get("rules_upserted") or 0)
                    except Exception:
                        pass
                phases["digest"] = {
                    "status": "completed",
                    "facts_linked": facts_linked,
                    "indexed_files": indexed_files,
                    "twin_rules_upserted": twin_rules_upserted,
                    "duration_ms": int((time.monotonic() - p1_t0) * 1000),
                }
            except Exception as exc:
                phases["digest"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p1_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "digest", **phases["digest"]})

            # ---------------------------------------------------------------
            # Phase 2: Evolve & Optimize
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "evolve", "status": "running", "trigger": trigger})
            p2_t0 = time.monotonic()
            evolve_details: list[dict[str, Any]] = []
            try:
                if evolver is not None and hasattr(evolver, "evolve_domain"):
                    candidate_domains: list[str] = []
                    if exp is not None and hasattr(exp, "list_fixes"):
                        fixes_now = exp.list_fixes(limit=10)
                        if fixes_now:
                            candidate_domains.extend(["debugging", "coding"])
                    if telemetry is not None and hasattr(telemetry, "get_analytics"):
                        an = telemetry.get_analytics(hours=48.0)
                        for tk in (an.get("by_task_kind") or []):
                            d = str(tk.get("task_kind") or "").strip().lower()
                            if d in ("coding", "debugging", "research", "architecture") and d not in candidate_domains:
                                candidate_domains.append(d)
                    if not candidate_domains:
                        candidate_domains = ["general"]

                    for dom in dict.fromkeys(candidate_domains):
                        ev_kw: dict[str, Any] = {
                            "experience_engine": exp,
                            "telemetry_engine": telemetry,
                            "brain": self._brain,
                            "bus": self._bus,
                        }
                        try:
                            sig_params = inspect.signature(evolver.evolve_domain).parameters
                            if "require_empirical_signal" in sig_params:
                                ev_kw["require_empirical_signal"] = True
                        except (TypeError, ValueError):
                            pass
                        ev_res = await _maybe_await(evolver.evolve_domain(dom, **ev_kw))
                        if isinstance(ev_res, Mapping):
                            promoted = bool(ev_res.get("promoted", False))
                            champ = ev_res.get("champion") if isinstance(ev_res.get("champion"), Mapping) else {}
                            fitness_val = ev_res.get("fitness")
                            if fitness_val is None:
                                fitness_val = champ.get("fitness_score")
                            evolve_details.append({"domain": dom, "promoted": promoted, "fitness": fitness_val})
                            if promoted:
                                domains_evolved.append(dom)
                phases["evolve"] = {
                    "status": "completed",
                    "domains_evolved": list(domains_evolved),
                    "details": evolve_details,
                    "duration_ms": int((time.monotonic() - p2_t0) * 1000),
                }
            except Exception as exc:
                phases["evolve"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p2_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "evolve", **phases["evolve"]})

            # ---------------------------------------------------------------
            # Phase 3: Workflow-to-Skill Auto-Crystallizer & Shortcut Registration
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "synthesize", "status": "running", "trigger": trigger})
            p3_t0 = time.monotonic()
            skipped_ephemeral = 0
            skipped_trivial = 0
            clusters_evaluated = 0
            skills_rejected_validation: list[dict[str, Any]] = []
            shortcut_ids: list[int] = []
            try:
                if exp is not None and skills is not None and hasattr(exp, "list_playbooks") and hasattr(skills, "create_skill"):
                    playbooks = exp.list_playbooks(limit=50)
                    clusters: dict[str, list[dict[str, Any]]] = {}
                    for pb in playbooks:
                        if not isinstance(pb, Mapping):
                            continue
                        succ = int(pb.get("success_count", 0) or 0)
                        if succ <= 0:
                            continue
                        title = str(pb.get("title") or "").strip()
                        trig_raw = str(pb.get("trigger_pattern") or "").strip()
                        summary_raw = str(pb.get("summary") or "").strip()
                        steps = _parse_playbook_steps(pb)
                        # Check ephemeral markers before single-step pruning so accord/UUID playbooks are counted accurately.
                        if _is_ephemeral_internal_playbook(title, trig_raw) or _is_ephemeral_internal_playbook(
                            " ".join(steps), summary_raw
                        ):
                            skipped_ephemeral += 1
                            continue
                        if not title or len(steps) < 2:
                            skipped_trivial += 1
                            continue
                        parsed_steps = [_parse_step(s) for s in steps]
                        sig = _workflow_signature(parsed_steps)
                        clusters.setdefault(sig, []).append(
                            {
                                "title": title,
                                "trigger_pattern": trig_raw,
                                "summary": summary_raw,
                                "success_count": succ,
                                "steps": steps,
                                "parsed_steps": parsed_steps,
                            }
                        )

                    existing_by_slug: dict[str, Mapping[str, Any]] = {}
                    existing_by_sig: dict[str, Mapping[str, Any]] = {}
                    if hasattr(skills, "list_skills"):
                        try:
                            for es in skills.list_skills() or []:
                                if not isinstance(es, Mapping):
                                    continue
                                es_slug = str(es.get("slug") or "").strip()
                                if es_slug:
                                    existing_by_slug[es_slug] = es
                                es_sig = str(es.get("playbook_signature") or "").strip()
                                if es_sig:
                                    existing_by_sig[es_sig] = es
                        except Exception:
                            pass

                    for sig, members in clusters.items():
                        total_runs = sum(m["success_count"] for m in members)
                        if total_runs < 2:
                            continue
                        clusters_evaluated += 1
                        compiled_steps, params, param_examples = _parameterize_cluster(members)
                        cluster_title = _derive_cluster_title(members, param_examples, members[0]["parsed_steps"])
                        slug = _slugify(f"sop-{cluster_title}")
                        shortcut_label = cluster_title[:64]

                        if (
                            slug in existing_by_slug
                            or sig in existing_by_sig
                            or (hasattr(skills, "read_skill") and skills.read_skill(slug) is not None)
                        ):
                            continue

                        triggers = _merge_cluster_triggers(members, cluster_title, slug, param_examples)
                        summary_txt = (
                            next((m["summary"] for m in members if m.get("summary")), "")
                            or f"Auto-crystallized workflow SOP from {total_runs} successful runs."
                        ).strip()
                        desc_txt = summary_txt[:200]
                        run_prompt = _build_run_prompt(cluster_title, slug, params)
                        instructions = _build_crystallized_instructions(
                            title=cluster_title,
                            summary_txt=summary_txt,
                            total_runs=total_runs,
                            compiled_steps=compiled_steps,
                            params=params,
                            param_examples=param_examples,
                            run_prompt=run_prompt,
                        )

                        candidate_payload = {
                            "slug": slug,
                            "name": cluster_title,
                            "description": desc_txt,
                            "triggers": triggers,
                            "instructions": instructions,
                            "shortcut": True,
                            "shortcut_label": shortcut_label,
                            "source": "ouroboros",
                            "verified": True,
                            "run_prompt": run_prompt,
                            "params": params,
                            "playbook_signature": sig,
                        }
                        if hasattr(skills, "validate_skill"):
                            val_pre = skills.validate_skill(candidate_payload, tool_registry=tool_registry)
                            if not val_pre.get("valid", False):
                                skills_rejected_validation.append(
                                    {
                                        "slug": slug,
                                        "title": cluster_title,
                                        "errors": list(val_pre.get("errors") or []),
                                    }
                                )
                                continue

                        _call_sync_compat(
                            skills.create_skill,
                            name=cluster_title,
                            description=desc_txt,
                            instructions=instructions,
                            triggers=triggers,
                            slug_override=slug,
                            shortcut=True,
                            shortcut_label=shortcut_label,
                            source="ouroboros",
                            verified=True,
                            run_prompt=run_prompt,
                            params=params,
                            playbook_signature=sig,
                        )

                        if hasattr(skills, "validate_skill"):
                            val_post = skills.validate_skill(slug, tool_registry=tool_registry)
                            if not val_post.get("valid", False):
                                if hasattr(skills, "delete_skill"):
                                    skills.delete_skill(slug)
                                skills_rejected_validation.append(
                                    {
                                        "slug": slug,
                                        "title": cluster_title,
                                        "errors": list(val_post.get("errors") or []),
                                    }
                                )
                                continue

                        shortcut_res: dict[str, Any] | None = None
                        if automation_engine is not None and hasattr(automation_engine, "upsert_skill_shortcut"):
                            raw_res = await _maybe_await(
                                automation_engine.upsert_skill_shortcut(
                                    slug,
                                    name=shortcut_label,
                                    action_prompt=run_prompt,
                                    description=desc_txt,
                                    triggers=triggers,
                                    params=params,
                                    shortcut_label=shortcut_label,
                                    playbook_signature=sig,
                                )
                            )
                            if isinstance(raw_res, Mapping):
                                shortcut_res = dict(raw_res)
                        elif (
                            memory_store is not None
                            and hasattr(memory_store, "list_automations")
                            and hasattr(memory_store, "create_automation")
                            and hasattr(memory_store, "update_automation")
                        ):
                            from core.automations import upsert_skill_shortcut_record

                            item, created_flag = await asyncio.to_thread(
                                upsert_skill_shortcut_record,
                                memory_store,
                                slug,
                                name=shortcut_label,
                                action_prompt=run_prompt,
                                description=desc_txt,
                                triggers=triggers,
                                params=params,
                                shortcut_label=shortcut_label,
                                playbook_signature=sig,
                            )
                            aid_raw = item.get("id")
                            aid_val = int(aid_raw) if isinstance(aid_raw, int) and not isinstance(aid_raw, bool) and aid_raw > 0 else None
                            self._emit(
                                "automation.shortcut.registered",
                                {
                                    "automation_id": aid_val,
                                    "skill_slug": slug,
                                    "name": item.get("name", shortcut_label),
                                    "shortcut_label": shortcut_label,
                                    "created": created_flag,
                                    "triggers": triggers,
                                    "params": params,
                                },
                            )
                            shortcut_res = {
                                "ok": True,
                                "created": created_flag,
                                "automation_id": aid_val,
                                "skill_slug": slug,
                                "automation": item,
                            }

                        if isinstance(shortcut_res, Mapping) and shortcut_res.get("ok"):
                            aid = shortcut_res.get("automation_id")
                            if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0 and hasattr(skills, "edit_skill"):
                                _call_sync_compat(skills.edit_skill, slug=slug, automation_id=aid)
                            if shortcut_res.get("created", True):
                                shortcuts_registered += 1
                                if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0:
                                    shortcut_ids.append(aid)

                        skills_synthesized.append(slug)
                        existing_by_slug[slug] = candidate_payload
                        existing_by_sig[sig] = candidate_payload
                phases["synthesize"] = {
                    "status": "completed",
                    "skills_synthesized": list(skills_synthesized),
                    "skipped_ephemeral": skipped_ephemeral,
                    "skipped_trivial": skipped_trivial,
                    "clusters_evaluated": clusters_evaluated,
                    "skills_rejected_validation": list(skills_rejected_validation),
                    "shortcuts_registered": shortcuts_registered,
                    "shortcut_ids": list(shortcut_ids),
                    "duration_ms": int((time.monotonic() - p3_t0) * 1000),
                }
            except Exception as exc:
                phases["synthesize"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p3_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "synthesize", **phases["synthesize"]})

            # ---------------------------------------------------------------
            # Phase 4: Sentinel Verification & Auto-Heal
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "heal_and_verify", "status": "running", "trigger": trigger})
            p4_t0 = time.monotonic()
            regression_detected = False
            sentinel_score: float | None = None
            heal_actions: list[str] = []
            try:
                if immune is not None and hasattr(immune, "auto_heal"):
                    heal_res = await _call_flexible(immune.auto_heal, brain=self._brain, bus=self._bus)
                    if isinstance(heal_res, Mapping):
                        issues_healed = int(heal_res.get("healed_count", 0) or 0)
                        raw_actions = heal_res.get("actions") or []
                        heal_actions = [
                            str(a.get("summary") or a.get("kind") or a) if isinstance(a, Mapping) else str(a)
                            for a in raw_actions
                        ]

                if sentinel is not None and hasattr(sentinel, "run_suite"):
                    sent_res = await _call_flexible(
                        sentinel.run_suite,
                        memory_store=memory_store,
                        indexer=indexer,
                        experience_engine=exp,
                        foresight_engine=foresight_engine,
                        prompt_evolver=evolver,
                        tool_registry=tool_registry,
                        immune_system=immune,
                        bus=self._bus,
                    )
                    if isinstance(sent_res, Mapping):
                        regression_detected = bool(sent_res.get("regression_detected", False))
                        raw_score = sent_res.get("score")
                        if raw_score is None:
                            raw_score = sent_res.get("overall_score")
                        if raw_score is not None:
                            sentinel_score = float(raw_score)
                        # Automatic safety rollback if newly promoted prompt caused regression!
                        if regression_detected and domains_evolved and evolver is not None and hasattr(evolver, "rollback_domain"):
                            for dom in domains_evolved:
                                rb_res = await _maybe_await(evolver.rollback_domain(dom))
                                if isinstance(rb_res, Mapping) and rb_res.get("ok", True):
                                    rolled_back_domains.append(dom)
                phases["heal_and_verify"] = {
                    "status": "completed",
                    "issues_healed": issues_healed,
                    "heal_actions": heal_actions,
                    "sentinel_score": sentinel_score,
                    "regression_detected": regression_detected,
                    "rolled_back_domains": list(rolled_back_domains),
                    "duration_ms": int((time.monotonic() - p4_t0) * 1000),
                }
            except Exception as exc:
                phases["heal_and_verify"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p4_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "heal_and_verify", **phases["heal_and_verify"]})

            # ---------------------------------------------------------------
            # Phase 5: Darwinian RSI Backlog Bridge (Evidence-Backed Only)
            # ---------------------------------------------------------------
            p5_t0 = time.monotonic()
            backlog_enqueued = 0
            try:
                if memory_store is not None and hasattr(memory_store, "upsert_rsi_backlog_item"):
                    import hashlib

                    arena_runs: list[Mapping[str, Any]] = []
                    if sim_arena is not None and hasattr(sim_arena, "list_runs"):
                        arena_runs = list(sim_arena.list_runs(limit=6) or [])
                    else:
                        arena_path = self._cycles_path.parent / "celestia_arena.json"
                        if arena_path.is_file():
                            try:
                                a_raw = json.loads(arena_path.read_text(encoding="utf-8"))
                                if isinstance(a_raw, Mapping) and isinstance(a_raw.get("runs"), list):
                                    arena_runs = [r for r in a_raw["runs"][-6:] if isinstance(r, Mapping)]
                                elif isinstance(a_raw, list):
                                    arena_runs = [r for r in a_raw[-6:] if isinstance(r, Mapping)]
                            except Exception:
                                pass

                    for ar in arena_runs:
                        verdict = str(ar.get("verdict") or "").upper()
                        probe_passed = ar.get("probe_passed")
                        if verdict == "VULNERABLE" or probe_passed is False:
                            tgt = str(ar.get("target") or "Kiri core module").strip()
                            vulns = ar.get("vulnerabilities") or []
                            v_txt = "; ".join(str(v)[:140] for v in vulns[:2]) if isinstance(vulns, list) else str(vulns)[:180]
                            fp = hashlib.sha256(f"arena:{tgt.lower()}".encode("utf-8")).hexdigest()[:24]
                            await asyncio.to_thread(
                                memory_store.upsert_rsi_backlog_item,
                                fingerprint=fp,
                                title=f"Harden Arena VULNERABLE target: {tgt[:100]}",
                                problem_statement=f"Red-Team Arena flagged '{tgt}' ({verdict}, probe_passed={probe_passed}): {v_txt or ar.get('summary_md', '')[:300]}",
                                source="arena_probe",
                                priority=8,
                                suggested_files=[tgt] if tgt.endswith(".py") else [],
                            )
                            backlog_enqueued += 1

                    if immune is not None and hasattr(immune, "get_status"):
                        im_now = immune.get_status() or {}
                        clusters = im_now.get("error_clusters") or []
                        if isinstance(clusters, Mapping):
                            clusters = list(clusters.values())
                        for cl in clusters[:3]:
                            if isinstance(cl, Mapping) and int(cl.get("count") or 0) >= 2:
                                sig = str(cl.get("signature") or "recurring fault").strip()
                                fp = hashlib.sha256(f"immune:{sig.lower()}".encode("utf-8")).hexdigest()[:24]
                                await asyncio.to_thread(
                                    memory_store.upsert_rsi_backlog_item,
                                    fingerprint=fp,
                                    title=f"Fix recurring immune fault ({cl.get('count')}x): {sig[:90]}",
                                    problem_statement=f"Immune system recorded {cl.get('count')} occurrences of fault cluster: {sig}",
                                    source="immune_cluster",
                                    priority=8,
                                    suggested_files=[],
                                )
                                backlog_enqueued += 1

                    if backlog_enqueued > 0 and hasattr(memory_store, "render_rsi_backlog_markdown"):
                        try:
                            await asyncio.to_thread(
                                memory_store.render_rsi_backlog_markdown,
                                self._cycles_path.parent / "rsi_backlog.md",
                            )
                        except Exception:
                            pass
                phases["darwinian_backlog_sync"] = {
                    "status": "completed",
                    "backlog_enqueued": backlog_enqueued,
                    "duration_ms": int((time.monotonic() - p5_t0) * 1000),
                }
            except Exception as exc:
                phases["darwinian_backlog_sync"] = {
                    "status": "failed",
                    "error": str(exc),
                    "duration_ms": int((time.monotonic() - p5_t0) * 1000),
                }

            self._cumulative["facts_linked"] += facts_linked
            self._cumulative["domains_evolved"] += len(domains_evolved)
            self._cumulative["skills_synthesized"] += len(skills_synthesized)
            self._cumulative["shortcuts_registered"] += shortcuts_registered
            self._cumulative["issues_healed"] += issues_healed
            self._cumulative["rollbacks_triggered"] += len(rolled_back_domains)

            cycle_record = {
                "ok": all(p.get("status") == "completed" for p in phases.values()),
                "cycle_id": cycle_id,
                "trigger": str(trigger or "manual"),
                "workspace_path": eff_ws,
                "phases": phases,
                "facts_linked": facts_linked,
                "domains_evolved": domains_evolved,
                "skills_synthesized": skills_synthesized,
                "shortcuts_registered": shortcuts_registered,
                "issues_healed": issues_healed,
                "rolled_back_domains": rolled_back_domains,
                "regression_detected": regression_detected,
                "sentinel_score": sentinel_score,
                "started_at": started_at,
                "finished_at": time.time(),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
            self._cycles.append(cycle_record)
            self._cycles = self._cycles[-self._max_cycles :]
            self._persist()
            self._emit("ouroboros.cycle.finished", cycle_record, priority=Priority.HIGH)

            # v11 Heavenly Principles homeostasis drift & event-triggered auto-conclave (non-fatal)
            hp_eng = self._resolve(None, "heavenly_principles")
            if hp_eng is not None and hasattr(hp_eng, "apply_ouroboros_homeostasis"):
                try:
                    hp_eng.apply_ouroboros_homeostasis()
                except Exception:
                    logger.debug("Ouroboros Shade homeostasis skipped", exc_info=True)
            conclave_eng = self._resolve(None, "shade_conclave")
            if (
                conclave_eng is not None
                and hasattr(conclave_eng, "maybe_trigger_auto_conclave")
                and (regression_detected or rolled_back_domains or skills_synthesized or issues_healed > 0)
            ):
                try:
                    ev_summary = (
                        f"Cycle {cycle_id}: healed={issues_healed}, skills={len(skills_synthesized)}, "
                        f"regression={regression_detected}, score={sentinel_score}"
                    )
                    await _call_flexible(
                        conclave_eng.maybe_trigger_auto_conclave,
                        event_kind="ouroboros_cycle",
                        summary=ev_summary,
                        caller_id="time",
                        invitee_ids=("reason", "death" if (regression_detected or issues_healed > 0) else "life"),
                        brain=self._brain,
                        registry=tool_registry,
                        auto_approve=True,
                    )
                except Exception:
                    logger.debug("Ouroboros auto-conclave skipped", exc_info=True)
            return cycle_record
        finally:
            self._running_cycle = False

    async def _daemon_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._cadence_s)
            except TimeoutError:
                if self._enabled and not self._stop_event.is_set():
                    try:
                        await self.run_cycle(trigger="scheduled")
                    except Exception:
                        logger.warning("Scheduled Ouroboros cycle failed", exc_info=True)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._daemon_loop(), name="ouroboros:metabolism")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def register_ouroboros_tools(registry: ToolRegistry, engine: OuroborosEngine | None = None) -> None:
    """Register `ouroboros_status` (`READ_ONLY`) and `ouroboros_run_cycle` (`SAFE_WRITE`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> OuroborosEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "ouroboros_engine", None)
            if isinstance(cand, OuroborosEngine):
                return cand
        return None

    async def _handle_status(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "OuroborosEngine unavailable."}), summary="ouroboros unavailable")
        st = eng.get_status()
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "status": st}, ensure_ascii=False),
            summary=f"ouroboros cycles={st['total_cycles']} enabled={st['enabled']}",
        )

    async def _handle_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "OuroborosEngine unavailable."}), summary="ouroboros unavailable")
        ws = str(args.get("workspace_path") or ctx.active_workspace_path or "").strip() or None
        trig = str(args.get("trigger") or "manual").strip() or "manual"
        res = await eng.run_cycle(trigger=trig, workspace_path=ws)
        return ToolResult(
            ok=bool(res.get("ok")),
            output=json.dumps(res, ensure_ascii=False),
            summary=f"ouroboros {res.get('cycle_id', '')}: linked={res.get('facts_linked', 0)}, skills={len(res.get('skills_synthesized', []))}",
        )

    registry.register(
        ToolSpec(
            name="ouroboros_status",
            description="Inspect Kiri's closed-loop Ouroboros self-sustaining metabolism status, cumulative evolution counters, and recent cycles.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_status,
            source="builtin",
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="ouroboros_run_cycle",
            description=(
                "Trigger Kiri's 4-phase Ouroboros self-sustaining metabolism cycle immediately: "
                "(1) Digest & consolidate recall/fixes into knowledge graph, (2) Evolve prompt champions, "
                "(3) Synthesize reusable SKILL.md SOPs from proven playbooks, (4) Auto-heal & Sentinel regression verify."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "trigger": {"type": "string", "description": "Trigger label (manual|idle|scheduled)."},
                    "workspace_path": {"type": "string", "description": "Optional workspace path for incremental RAG indexing."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_run,
            source="builtin",
            worker_allowed=True,
        )
    )
