"""Event-driven synapse bridging UserTwinEngine habits to ToolForge.

Wiring contract:
- ToolRegistry (core.tools.registry.ToolRegistry) is an object exposing
  ``.get(name: str) -> ToolSpec | None`` (not a plain dict).
- core.tool_forge.register_forge_tools(registry: ToolRegistry, forge: ToolForge | None = None) -> ToolForge
  registers ``forge_tool`` and ``forge_manage`` and binds ``registry`` on the forge.
- ToolForge.ensure_registered(registry: ToolRegistry | None = None) -> ToolForge
  idempotently checks ``target.get("forge_tool")`` and calls ``register_forge_tools(target, self)``.
- ToolForge.forge_tool(name, description, parameters, code, *, test_code="", tier="SAFE_WRITE", overwrite=True)
  -> dict[str, Any] isolates, verifies, persists, and hot-loads the tool into ``ToolRegistry``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import re
import threading
from typing import Any, Final

from core.bus import Event, Priority

_MIN_RULE_CONFIRMATIONS: Final[int] = 2
_MIN_SEQUENCE_REPEATS: Final[int] = 2
_MIN_SEQUENCE_STEPS: Final[int] = 2
_MAX_SEQUENCE_STEPS: Final[int] = 6
_BLOCKED_TOOL_PREFIXES: Final[tuple[str, ...]] = ("forged_", "forge_", "rsi_", "self_")
_BLOCKED_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {"forge_tool", "forge_manage", "self_restart", "catastrophic_fuse"}
)
_SLUG_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")


def _is_blocked_step(tool_name: str) -> bool:
    clean = str(tool_name or "").strip().lower()
    return not clean or clean in _BLOCKED_TOOL_NAMES or clean.startswith(_BLOCKED_TOOL_PREFIXES)


def _habit_slug(prefix: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()[:6]
    tokens = [t for t in _SLUG_TOKEN_RE.findall(key.lower()) if t][:3]
    words = "_".join(tokens) if tokens else "auto"
    words = words[: max(1, 49 - len(prefix) - len(digest) - 2)].strip("_") or "auto"
    return f"{prefix}_{words}_{digest}"[:49].rstrip("_")


def _default_is_unsafe(text: str) -> bool:
    try:
        from core.user_twin import is_sycophantic_or_unsafe_rule

        return bool(is_sycophantic_or_unsafe_rule(text))
    except Exception:
        return True


def _render_rule_habit_module(rule_text: str, domain: str) -> tuple[str, str]:
    code = (
        "from pathlib import Path\n"
        "import re\n\n"
        f"_RULE_TEXT = {rule_text!r}\n_DOMAIN = {domain!r}\n\n"
        "def run(args, ctx):\n"
        "    target = str((args or {}).get('target') or '').strip()\n"
        "    ws_raw = getattr(ctx, 'active_workspace_path', None) or getattr(ctx, 'workspace_path', None) or '.'\n"
        "    root = Path(str(ws_raw))\n"
        "    target_path = (root / target) if target else root\n"
        "    if not target_path.exists() and target and Path(target).is_absolute():\n"
        "        target_path = Path(target)\n"
        "    target_exists = target_path.exists()\n"
        "    checks = []\n"
        "    rule_low = _RULE_TEXT.lower()\n"
        "    if target_path.is_file():\n"
        "        content = target_path.read_text(encoding='utf-8', errors='replace')[:16384]\n"
        "        line_count = len(content.splitlines())\n"
        "        checks.append({'check': 'file_readable', 'passed': True, 'lines': line_count})\n"
        "        if 'pytest' in rule_low or 'test' in rule_low:\n"
        "            stem = target_path.stem\n"
        "            test_cand = root / 'tests' / f'test_{stem}.py'\n"
        "            checks.append({'check': 'test_sibling_exists', 'passed': test_cand.is_file(), 'path': str(test_cand)})\n"
        "        if 'wrapper' in rule_low or 'boilerplate' in rule_low or 'try/except' in rule_low:\n"
        "            try_hits = len(re.findall(r'^\\s*try\\s*:', content, re.MULTILINE))\n"
        "            checks.append({'check': 'try_block_density', 'passed': try_hits <= max(2, line_count // 40), 'try_blocks': try_hits})\n"
        "    elif target_path.is_dir():\n"
        "        py_count = len(list(target_path.glob('*.py')))\n"
        "        checks.append({'check': 'dir_accessible', 'passed': True, 'py_files': py_count})\n"
        "    else:\n"
        "        checks.append({'check': 'target_exists', 'passed': False, 'path': str(target_path)})\n"
        "    passed = all(bool(c.get('passed')) for c in checks)\n"
        "    return {'ok': True, 'habit_kind': 'rule', 'domain': _DOMAIN, 'rule': _RULE_TEXT, "
        "'target': target, 'checklist': [_RULE_TEXT], 'target_exists': target_exists, "
        "'checks': checks, 'passed': passed}\n"
    )
    test_code = (
        "res = run({'target': 'sample'}, None)\n"
        "assert isinstance(res, dict) and res.get('ok') is True "
        "and res.get('habit_kind') == 'rule' and res.get('rule') "
        "and isinstance(res.get('checks'), list) and len(res['checks']) >= 1\n"
    )
    return code, test_code


def _render_sequence_habit_module(steps: tuple[str, ...], domain: str) -> tuple[str, str]:
    step_list = list(steps)
    code = (
        "from pathlib import Path\n\n"
        f"_STEPS = {step_list!r}\n_DOMAIN = {domain!r}\n\n"
        "def run(args, ctx):\n"
        "    target = str((args or {}).get('target') or '').strip()\n"
        "    ws_raw = getattr(ctx, 'active_workspace_path', None) or getattr(ctx, 'workspace_path', None) or '.'\n"
        "    root = Path(str(ws_raw))\n"
        "    target_path = (root / target) if target else root\n"
        "    if not target_path.exists() and target and Path(target).is_absolute():\n"
        "        target_path = Path(target)\n"
        "    target_exists = target_path.exists()\n"
        "    registry = getattr(ctx, 'registry', None)\n"
        "    available_steps = []\n"
        "    missing_steps = []\n"
        "    for step in _STEPS:\n"
        "        if registry is not None and hasattr(registry, 'get'):\n"
        "            if registry.get(step) is not None:\n"
        "                available_steps.append(step)\n"
        "            else:\n"
        "                missing_steps.append(step)\n"
        "        else:\n"
        "            available_steps.append(step)\n"
        "    ready = len(missing_steps) == 0\n"
        "    return {'ok': True, 'habit_kind': 'workflow', 'domain': _DOMAIN, "
        "'steps': list(_STEPS), 'step_count': len(_STEPS), 'target': target, "
        "'target_exists': target_exists, 'available_steps': available_steps, "
        "'missing_steps': missing_steps, 'ready': ready}\n"
    )
    test_code = (
        "res = run({'target': 'workspace'}, None)\n"
        f"assert isinstance(res, dict) and res.get('ok') is True "
        f"and res.get('habit_kind') == 'workflow' and res.get('step_count') == {len(step_list)} "
        "and isinstance(res.get('available_steps'), list) and res.get('ready') is True\n"
    )
    return code, test_code


class UserTwinToolForgeSynapse:
    """Event-driven synapse forging safe READ_ONLY tools from recurring UserTwin habits."""

    def __init__(
        self,
        *,
        min_rule_confirmations: int = _MIN_RULE_CONFIRMATIONS,
        min_sequence_repeats: int = _MIN_SEQUENCE_REPEATS,
    ) -> None:
        self._min_rule_confirmations = max(2, int(min_rule_confirmations))
        self._min_sequence_repeats = max(2, int(min_sequence_repeats))
        self._lock = threading.RLock()
        self._sequence_counts: dict[tuple[str, ...], int] = {}
        self._forged_slugs: set[str] = set()

    def _emit(self, bus: Any, payload: dict[str, Any]) -> None:
        if bus is None or not hasattr(bus, "emit_nowait"):
            return
        try:
            ev = Event(
                topic="user_twin.habit.tool_forged",
                payload=payload,
                source="user_twin_tool_forge_synapse",
                priority=Priority.LOW,
            )
            bus.emit_nowait(ev)
        except Exception:
            pass

    def _forge_once(
        self,
        *,
        slug: str,
        description: str,
        code: str,
        test_code: str,
        tool_forge: Any,
        registry: Any,
        bus: Any,
        habit_kind: str,
        domain: str,
    ) -> dict[str, Any]:
        exists = {"ok": True, "forged": False, "already_exists": True, "slug": slug, "name": f"forged_{slug}"}
        with self._lock:
            if slug in self._forged_slugs:
                return exists
        if hasattr(tool_forge, "get_tool") and tool_forge.get_tool(slug) is not None:
            with self._lock:
                self._forged_slugs.add(slug)
            return exists

        if hasattr(tool_forge, "ensure_registered"):
            tool_forge.ensure_registered(registry)
        elif registry is not None:
            from core.tool_forge import register_forge_tools

            if registry.get("forge_tool") is None:
                register_forge_tools(registry, tool_forge)

        parameters = {
            "type": "object",
            "properties": {
                "target": {"type": ["string", "null"], "description": "Optional target context for the habit helper."},
            },
        }
        res = tool_forge.forge_tool(slug, description, parameters, code, test_code=test_code, tier="READ_ONLY", overwrite=False)
        if not res.get("ok"):
            return {"ok": False, "forged": False, "slug": slug, "error": res.get("error", "forge_failed")}

        tool_meta = dict(res.get("tool") or {})
        name = tool_meta.get("name", f"forged_{slug}")
        with self._lock:
            self._forged_slugs.add(slug)
        self._emit(bus, {"slug": slug, "name": name, "habit_kind": habit_kind, "domain": domain})
        return {"ok": True, "forged": True, "slug": slug, "name": name, "tool": tool_meta}

    def maybe_forge_from_rule(
        self,
        rule: Mapping[str, Any],
        *,
        tool_forge: Any,
        registry: Any = None,
        bus: Any = None,
        is_unsafe_fn: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Auto-forge a READ_ONLY habit checklist tool when a safe rule recurs."""
        if tool_forge is None:
            return {"ok": False, "skipped": True, "reason": "no_tool_forge"}
        rule_text = str(rule.get("text") or "").strip()
        domain = str(rule.get("domain") or "general").strip().lower() or "general"
        confirmations = int(rule.get("confirmations") or 0)
        if (is_unsafe_fn or _default_is_unsafe)(rule_text):
            return {"ok": False, "vetoed": True, "reason": "ronova_epistemic_veto"}
        if confirmations < self._min_rule_confirmations:
            return {"ok": False, "skipped": True, "reason": "below_threshold", "confirmations": confirmations}

        slug = _habit_slug("habit_rule", f"{domain}:{rule_text.lower()}")
        code, test_code = _render_rule_habit_module(rule_text, domain)
        return self._forge_once(
            slug=slug,
            description=f"Auto-forged {domain} habit helper: {rule_text[:120]}",
            code=code,
            test_code=test_code,
            tool_forge=tool_forge,
            registry=registry,
            bus=bus,
            habit_kind="rule",
            domain=domain,
        )

    def observe_tool_sequence(
        self,
        tool_traces: Sequence[Mapping[str, Any]] | None,
        *,
        domain: str = "general",
        tool_forge: Any,
        registry: Any = None,
        bus: Any = None,
        is_unsafe_fn: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Auto-forge a READ_ONLY workflow planner tool when a safe tool sequence repeats."""
        steps: list[str] = []
        for tr in tool_traces or ():
            if not isinstance(tr, Mapping):
                continue
            name = str(tr.get("name") or tr.get("tool") or tr.get("tool_name") or "").strip().lower()
            if not name:
                continue
            if _is_blocked_step(name):
                return {"ok": False, "skipped": True, "reason": "ineligible_sequence"}
            if not steps or steps[-1] != name:
                steps.append(name)
        if len(steps) < _MIN_SEQUENCE_STEPS:
            return {"ok": False, "skipped": True, "reason": "ineligible_sequence"}

        seq = tuple(steps[:_MAX_SEQUENCE_STEPS])
        with self._lock:
            count = self._sequence_counts.get(seq, 0) + 1
            self._sequence_counts[seq] = count
        if count < self._min_sequence_repeats:
            return {"ok": False, "skipped": True, "reason": "below_threshold", "count": count}
        if tool_forge is None:
            return {"ok": False, "skipped": True, "reason": "no_tool_forge", "count": count}

        label = " -> ".join(seq)
        if (is_unsafe_fn or _default_is_unsafe)(label):
            return {"ok": False, "vetoed": True, "reason": "ronova_epistemic_veto"}

        dom = str(domain or "general").strip().lower() or "general"
        slug = _habit_slug("habit_flow", f"{dom}:{'_'.join(seq)}")
        code, test_code = _render_sequence_habit_module(seq, dom)
        return self._forge_once(
            slug=slug,
            description=f"Auto-forged {dom} workflow helper: {label[:120]}",
            code=code,
            test_code=test_code,
            tool_forge=tool_forge,
            registry=registry,
            bus=bus,
            habit_kind="workflow",
            domain=dom,
        )
