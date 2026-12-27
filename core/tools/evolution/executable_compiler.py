from __future__ import annotations

import ast
import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Final

from core.tools import forge_bench, lab_bench

_VALID_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_SAFE_FIELD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ALLOWED_TEXT_OPS: Final[frozenset[str]] = frozenset({
    "strip", "lower", "upper", "reverse", "slugify",
    "regex_replace", "regex_extract", "word_count", "char_count", "line_count", "sha256_prefix",
})
_ALLOWED_FILTER_OPS: Final[frozenset[str]] = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "contains"})
_PATH_ARG_NAMES: Final[frozenset[str]] = frozenset({"path", "file", "file_path", "filepath", "target_path"})


@dataclass(frozen=True, slots=True)
class CompiledSkillResult:
    ok: bool; stage: str; slug: str; name: str; description: str; source: str
    parameters: dict[str, Any] = field(default_factory=dict)
    compiler_mode: str = "raw_python"
    forge_bench: dict[str, Any] | None = None
    stdout: str = ""; stderr: str = ""
    results: tuple[dict[str, Any], ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "stage": self.stage, "slug": self.slug, "name": self.name,
            "description": self.description, "source": self.source,
            "parameters": dict(self.parameters), "compiler_mode": self.compiler_mode,
            "forge_bench": dict(self.forge_bench) if isinstance(self.forge_bench, Mapping) else None,
            "stdout": self.stdout, "stderr": self.stderr,
            "results": [dict(r) for r in self.results], "reason": self.reason,
        }


def _normalize_slug(raw_name: str) -> str:
    clean = str(raw_name or "").strip().lower()
    return clean[len("forged_"):] if clean.startswith("forged_") else clean


def _safe_field(raw: Any, default: str) -> str:
    val = str(raw or default).strip()
    return val if _SAFE_FIELD_RE.match(val) else default


def _is_constant_dict(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Dict) and all(
        (k is None or isinstance(k, ast.Constant)) and isinstance(v, ast.Constant)
        for k, v in zip(node.keys, node.values)
    )


def _is_arg_reference(node: ast.AST | None, arg_name: str) -> bool:
    if node is None or not arg_name:
        return False
    if isinstance(node, ast.Name) and node.id == arg_name:
        return True
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == arg_name:
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if isinstance(node.func.value, ast.Name) and node.func.value.id == arg_name and node.func.attr == "get":
            return True
    return False


def _is_trivial_echo_return(node: ast.AST | None, arg_name: str) -> bool:
    if node is None or isinstance(node, ast.Constant) or _is_constant_dict(node):
        return True
    if _is_arg_reference(node, arg_name):
        return True
    if isinstance(node, ast.Dict):
        return all(
            (k is None or isinstance(k, ast.Constant)) and (isinstance(v, ast.Constant) or _is_arg_reference(v, arg_name))
            for k, v in zip(node.keys, node.values)
        )
    return False


def _sanitize_source_for_write(source: str) -> str:
    return str(lab_bench.redact_secrets(str(source or "")))


def _write_contained_skill_file(source: str, output_path: Path | str, workspace_root: Path | None) -> Path:
    raw = str(output_path).strip()
    if not raw or "\x00" in raw:
        raise lab_bench.LabContainmentError("output_path must be a non-empty path without null bytes.")
    target = Path(raw)
    if workspace_root is not None:
        ws = Path(workspace_root).resolve(strict=False)
        target = (target if target.is_absolute() else (ws / target)).resolve(strict=False)
        try:
            target.relative_to(ws)
        except ValueError as exc:
            raise lab_bench.LabContainmentError(f"output_path escapes workspace root: {raw}") from exc
    else:
        target = target.resolve(strict=False)
    if target.name == ".env" or target.name.startswith(".env."):
        raise lab_bench.LabContainmentError(f"Writing to .env file is blocked: {target.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_sanitize_source_for_write(source), encoding="utf-8")
    return target


def _validate_executable_ast(source: str) -> tuple[bool, str]:
    src = str(source or "")
    if not src.strip():
        return False, "Skill source must not be empty."
    try:
        tree = ast.parse(src, filename="<compiled_skill>")
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"
    run_node = next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "run"),
        None,
    )
    if run_node is None:
        return False, "Compiled tool must define a top-level `def run(args, ctx)` or `async def run(args, ctx)`."
    all_pos = list(run_node.args.posonlyargs) + list(run_node.args.args)
    if len(all_pos) + (1 if run_node.args.vararg else 0) < 1:
        return False, "`run` must accept at least `(args, ctx)` parameters."
    body = [
        stmt for stmt in run_node.body
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
    ]
    if not body or all(isinstance(stmt, ast.Pass) for stmt in body):
        return False, "Tool `run()` must contain real executable logic, not an empty/pass stub."
    first_arg = all_pos[0].arg if all_pos else (run_node.args.vararg.arg if run_node.args.vararg else "")
    if len(body) == 1 and isinstance(body[0], ast.Return) and _is_trivial_echo_return(body[0].value, first_arg):
        return False, "Tool `run()` must perform real input-dependent computation, not return a static literal/dict or echo args."
    return True, ""


def _default_params(parameters: Mapping[str, Any] | None, field_name: str, prop_schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(parameters, Mapping):
        return dict(parameters)
    return {"type": "object", "properties": {field_name: prop_schema}, "required": [field_name]}


def _emit_text_transform(spec: Mapping[str, Any], parameters: Mapping[str, Any] | None) -> tuple[str, dict[str, Any], str]:
    field_name = _safe_field(spec.get("input_field"), "text")
    raw_ops = spec.get("operations") if isinstance(spec.get("operations"), Sequence) and not isinstance(spec.get("operations"), (str, bytes)) else []
    ops: list[dict[str, Any]] = []
    for item in raw_ops:
        if isinstance(item, str) and item.strip().lower() in _ALLOWED_TEXT_OPS:
            ops.append({"op": item.strip().lower()})
        elif isinstance(item, Mapping):
            op = str(item.get("op") or "").strip().lower()
            if op not in _ALLOWED_TEXT_OPS:
                return "", {}, f"Unsupported text_transform op: {op!r}."
            ops.append(dict(item, op=op))
    if not ops:
        ops = [{"op": "strip"}, {"op": "upper"}, {"op": "word_count"}]
    params = _default_params(parameters, field_name, {"type": "string", "description": f"Input text for {field_name}."})
    code = (
        "import hashlib, re\n"
        f"_INPUT_FIELD = {field_name!r}\n_OPS = {ops!r}\n\n"
        "def run(args, ctx):\n"
        "    current = str((args or {}).get(_INPUT_FIELD, ''))\n"
        "    metrics, matches = {}, []\n"
        "    for step in _OPS:\n"
        "        op = step['op']\n"
        "        if op == 'strip': current = current.strip()\n"
        "        elif op == 'lower': current = current.lower()\n"
        "        elif op == 'upper': current = current.upper()\n"
        "        elif op == 'reverse': current = current[::-1]\n"
        "        elif op == 'slugify': current = re.sub(r'[^a-z0-9]+', '-', current.lower()).strip('-')\n"
        "        elif op == 'regex_replace': current = re.sub(str(step.get('pattern', '')), str(step.get('replacement', '')), current)\n"
        "        elif op == 'regex_extract': matches = re.findall(str(step.get('pattern', r'\\w+')), current)\n"
        "        elif op == 'word_count': metrics['word_count'] = len(current.split())\n"
        "        elif op == 'char_count': metrics['char_count'] = len(current)\n"
        "        elif op == 'line_count': metrics['line_count'] = len(current.splitlines()) if current else 0\n"
        "        elif op == 'sha256_prefix': metrics['sha256_prefix'] = hashlib.sha256(current.encode('utf-8')).hexdigest()[:12]\n"
        "    out = {'ok': True, 'transformed': current, 'metrics': metrics}\n"
        "    if matches: out['matches'] = matches\n"
        "    return out\n"
    )
    return code, params, ""


def _emit_numeric_pipeline(spec: Mapping[str, Any], parameters: Mapping[str, Any] | None) -> tuple[str, dict[str, Any], str]:
    field_name = _safe_field(spec.get("input_field"), "values")
    scale, offset = float(spec.get("scale", 1.0)), float(spec.get("offset", 0.0))
    clamp_min = float(spec["clamp_min"]) if spec.get("clamp_min") is not None else None
    clamp_max = float(spec["clamp_max"]) if spec.get("clamp_max") is not None else None
    precision = max(0, min(12, int(spec.get("precision", 4))))
    params = _default_params(parameters, field_name, {"type": "array", "items": {"type": "number"}, "description": "Input numbers."})
    code = (
        "import math, statistics\n"
        f"_INPUT_FIELD = {field_name!r}\n_SCALE, _OFFSET = {scale!r}, {offset!r}\n"
        f"_CLAMP_MIN, _CLAMP_MAX, _PRECISION = {clamp_min!r}, {clamp_max!r}, {precision!r}\n\n"
        "def run(args, ctx):\n"
        "    raw = (args or {}).get(_INPUT_FIELD)\n"
        "    seq = raw if isinstance(raw, (list, tuple)) else ([] if raw is None else [raw])\n"
        "    vals = []\n"
        "    for item in seq:\n"
        "        if isinstance(item, bool): continue\n"
        "        num = float(item) * _SCALE + _OFFSET\n"
        "        if not math.isfinite(num): continue\n"
        "        if _CLAMP_MIN is not None and num < _CLAMP_MIN: num = _CLAMP_MIN\n"
        "        if _CLAMP_MAX is not None and num > _CLAMP_MAX: num = _CLAMP_MAX\n"
        "        vals.append(round(num, _PRECISION))\n"
        "    if not vals:\n"
        "        return {'ok': True, 'count': 0, 'sum': 0.0, 'mean': 0.0, 'min': None, 'max': None, 'stdev': 0.0, 'values': []}\n"
        "    stdev = round(statistics.stdev(vals), _PRECISION) if len(vals) > 1 else 0.0\n"
        "    return {'ok': True, 'count': len(vals), 'sum': round(sum(vals), _PRECISION), 'mean': round(statistics.fmean(vals), _PRECISION), 'min': min(vals), 'max': max(vals), 'stdev': stdev, 'values': vals}\n"
    )
    return code, params, ""


def _emit_record_filter(spec: Mapping[str, Any], parameters: Mapping[str, Any] | None) -> tuple[str, dict[str, Any], str]:
    records_field = _safe_field(spec.get("input_field"), "records")
    filter_field = _safe_field(spec.get("filter_field"), "value")
    op = str(spec.get("op") or "eq").strip().lower()
    if op not in _ALLOWED_FILTER_OPS:
        return "", {}, f"Unsupported record_filter op: {op!r}."
    target_val = spec.get("value")
    raw_sel = spec.get("select_fields")
    select_fields = [_safe_field(f, "") for f in raw_sel if _safe_field(f, "")] if isinstance(raw_sel, Sequence) and not isinstance(raw_sel, (str, bytes)) else []
    params = _default_params(parameters, records_field, {"type": "array", "items": {"type": "object"}, "description": "Records to filter."})
    code = (
        f"_RECORDS_FIELD, _FILTER_FIELD, _OP = {records_field!r}, {filter_field!r}, {op!r}\n"
        f"_VALUE, _SELECT = {target_val!r}, {select_fields!r}\n\n"
        "def run(args, ctx):\n"
        "    rows = [r for r in ((args or {}).get(_RECORDS_FIELD) or []) if isinstance(r, dict)]\n"
        "    matched = []\n"
        "    for row in rows:\n"
        "        v, hit = row.get(_FILTER_FIELD), False\n"
        "        if _OP == 'eq': hit = v == _VALUE\n"
        "        elif _OP == 'ne': hit = v != _VALUE\n"
        "        elif _OP == 'contains': hit = v is not None and str(_VALUE) in str(v)\n"
        "        elif v is not None and _VALUE is not None:\n"
        "            try:\n"
        "                fv, tv = float(v), float(_VALUE)\n"
        "                hit = {'gt': fv > tv, 'gte': fv >= tv, 'lt': fv < tv, 'lte': fv <= tv}.get(_OP, False)\n"
        "            except (TypeError, ValueError): hit = False\n"
        "        if hit: matched.append({k: row.get(k) for k in _SELECT} if _SELECT else dict(row))\n"
        "    total = len(rows)\n"
        "    return {'ok': True, 'total': total, 'matched_count': len(matched), 'match_rate': round(len(matched) / total, 4) if total else 0.0, 'matched': matched}\n"
    )
    return code, params, ""


def _emit_file_inspect(spec: Mapping[str, Any], parameters: Mapping[str, Any] | None) -> tuple[str, dict[str, Any], str]:
    field_name = _safe_field(spec.get("input_field"), "path")
    pat_str = str(spec["pattern"]) if spec.get("pattern") is not None else ""
    params = _default_params(parameters, field_name, {"type": "string", "description": "Relative path inside workspace."})
    code = (
        "from pathlib import Path\nimport re\n"
        f"_PATH_FIELD, _PATTERN = {field_name!r}, {pat_str!r}\n\n"
        "def run(args, ctx):\n"
        "    raw_path = str((args or {}).get(_PATH_FIELD) or '').strip()\n"
        "    if not raw_path or '\\x00' in raw_path: raise ValueError('A valid workspace-relative path is required.')\n"
        "    ws_root = Path(getattr(ctx, 'active_workspace_path', '.') or '.').resolve(strict=False)\n"
        "    cand = Path(raw_path)\n"
        "    target = (cand if cand.is_absolute() else (ws_root / cand)).resolve(strict=False)\n"
        "    if target.name == '.env' or target.name.startswith('.env.'):\n"
        "        raise PermissionError(f'Access to .env file is blocked: {target.name}')\n"
        "    target.relative_to(ws_root)\n"
        "    text = target.read_text(encoding='utf-8', errors='replace')\n"
        "    lines = text.splitlines()\n"
        "    out = {'ok': True, 'file': target.name, 'bytes': len(text.encode('utf-8')), 'lines': len(lines), 'non_empty_lines': sum(1 for ln in lines if ln.strip()), 'words': len(text.split())}\n"
        "    if _PATTERN: out['pattern_matches'] = len(re.findall(_PATTERN, text))\n"
        "    return out\n"
    )
    return code, params, ""


def compile_skill_spec(
    name: str, description: str, *, code: str = "",
    skill_spec: Mapping[str, Any] | None = None,
    parameters: Mapping[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any], str, str]:
    """Compile a declarative skill_spec or validate raw Python source into executable tool code."""
    del name, description
    raw_code = str(code or "")
    if raw_code.strip():
        ok_ast, ast_err = _validate_executable_ast(raw_code)
        eff_params = dict(parameters) if isinstance(parameters, Mapping) else {"type": "object", "properties": {}}
        return ok_ast, (raw_code if ok_ast else ""), eff_params, "raw_python", ast_err
    if not isinstance(skill_spec, Mapping):
        return False, "", {}, "missing", "Either executable Python `code` or declarative `skill_spec` is required."
    kind = str(skill_spec.get("kind") or skill_spec.get("type") or "").strip().lower()
    emitters = {
        "text_transform": _emit_text_transform, "transform": _emit_text_transform,
        "numeric": _emit_numeric_pipeline, "math_pipeline": _emit_numeric_pipeline,
        "record_filter": _emit_record_filter, "json_query": _emit_record_filter,
        "file_inspect": _emit_file_inspect,
    }
    emitter = emitters.get(kind)
    if emitter is None:
        return False, "", {}, f"spec:{kind or 'unknown'}", f"Unsupported skill_spec kind: {kind!r}."
    compiled_src, eff_params, err = emitter(skill_spec, parameters)
    if err:
        return False, "", {}, f"spec:{kind}", err
    ok_ast, ast_err = _validate_executable_ast(compiled_src)
    return (ok_ast, compiled_src if ok_ast else "", eff_params, f"spec:{kind}", ast_err)


def _check_containment_paths(
    workspace_root: Path | None,
    skill_spec: Mapping[str, Any] | None,
    test_cases: Sequence[Mapping[str, Any]] | None,
) -> tuple[bool, str]:
    if workspace_root is None:
        return True, ""
    candidates: list[str] = []
    input_field = ""
    if isinstance(skill_spec, Mapping):
        if isinstance(raw := skill_spec.get("path"), str) and raw.strip():
            candidates.append(raw)
        if str(skill_spec.get("kind") or skill_spec.get("type") or "").strip().lower() == "file_inspect":
            input_field = _safe_field(skill_spec.get("input_field"), "path")
    for case in (test_cases or ()):
        if not isinstance(case, Mapping):
            continue
        args = case.get("args") if isinstance(case.get("args"), Mapping) else case
        for k, v in args.items():
            if isinstance(v, str) and v.strip() and (str(k) in _PATH_ARG_NAMES or (input_field and str(k) == input_field)):
                candidates.append(v)
    for raw_path in candidates:
        try:
            lab_bench.resolve_contained_path(workspace_root, raw_path)
        except lab_bench.LabContainmentError as exc:
            return False, str(exc)
        except FileNotFoundError:
            continue
    return True, ""


def compile_and_verify_skill(
    name: str, description: str, *, code: str = "",
    skill_spec: Mapping[str, Any] | None = None,
    parameters: Mapping[str, Any] | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | None = None,
    output_path: Path | str | None = None,
    timeout_s: float = 4.5, require_non_echo: bool = True,
) -> dict[str, Any]:
    """Compile a skill spec or Python source and verify real input-dependent execution under LabBench containment."""
    slug = _normalize_slug(name)
    reg_name = str(name or "").strip().lower()
    if not reg_name.startswith("forged_"):
        reg_name = f"forged_{slug}"
    eff_desc = str(description or f"Forged tool {reg_name}").strip()

    if not _VALID_SLUG_RE.match(slug):
        return CompiledSkillResult(
            ok=False, stage="validate", slug=slug, name=reg_name, description=eff_desc,
            source="", reason=f"Invalid tool name {name!r}; must match ^[a-z][a-z0-9_]{{1,48}}$.",
        ).to_dict()

    ok_cmp, compiled_src, eff_params, mode, cmp_err = compile_skill_spec(
        name, eff_desc, code=code, skill_spec=skill_spec, parameters=parameters,
    )
    if not ok_cmp:
        return CompiledSkillResult(
            ok=False, stage="compile", slug=slug, name=reg_name, description=eff_desc,
            source="", parameters=eff_params, compiler_mode=mode, reason=cmp_err,
        ).to_dict()

    ok_ct, ct_err = _check_containment_paths(workspace_root, skill_spec, test_cases)
    if not ok_ct:
        return CompiledSkillResult(
            ok=False, stage="containment", slug=slug, name=reg_name, description=eff_desc,
            source=compiled_src, parameters=eff_params, compiler_mode=mode, reason=ct_err,
        ).to_dict()

    sanitized_src = _sanitize_source_for_write(compiled_src)
    bench = forge_bench.verify_forged_tool(
        sanitized_src, parameters=eff_params, test_cases=test_cases,
        workspace_root=workspace_root, timeout_s=timeout_s, require_non_echo=require_non_echo,
    )
    results = tuple(dict(r) for r in (bench.get("results") or ()) if isinstance(r, Mapping))
    stdout, stderr = str(bench.get("stdout") or ""), str(bench.get("stderr") or "")
    fail_reason = "" if bench.get("ok") else str(bench.get("reason") or "Behavioral verification failed.")
    if not fail_reason and isinstance(skill_spec, Mapping):
        assert_keys = skill_spec.get("assert_keys")
        if isinstance(assert_keys, Sequence) and not isinstance(assert_keys, (str, bytes)):
            req_keys = [str(k) for k in assert_keys if str(k).strip()]
            for item in results:
                out_val = item.get("output")
                missing = [k for k in req_keys if not isinstance(out_val, Mapping) or k not in out_val]
                if missing:
                    fail_reason = f"Output missing required assert_keys: {missing}."
                    break
    written_path = ""
    if not fail_reason and output_path is not None:
        try:
            written_path = str(_write_contained_skill_file(sanitized_src, output_path, workspace_root))
        except (lab_bench.LabContainmentError, OSError) as exc:
            fail_reason = str(exc)
    payload = lab_bench.redact_secrets(
        CompiledSkillResult(
            ok=not fail_reason, stage="forge_bench" if fail_reason else "ok",
            slug=slug, name=reg_name, description=eff_desc, source=sanitized_src,
            parameters=eff_params, compiler_mode=mode, forge_bench=bench,
            stdout=stdout, stderr=stderr, results=results, reason=fail_reason,
        ).to_dict()
    )
    if written_path:
        payload["written_path"] = written_path
    return payload


def register_executable_compiler_tool(registry: Any) -> None:
    """Register the compile_and_verify_skill tool on a ToolRegistry."""
    from core.tools.registry import ToolContext, ToolResult, ToolSpec, ToolTier

    async def _handle_compile_and_verify_skill(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_ws = getattr(ctx, "active_workspace_path", None)
        ws_root = Path(raw_ws) if raw_ws else None
        res = await asyncio.to_thread(
            compile_and_verify_skill,
            str(args.get("name") or ""),
            str(args.get("description") or ""),
            code=str(args.get("code") or ""),
            skill_spec=args.get("skill_spec") if isinstance(args.get("skill_spec"), Mapping) else None,
            parameters=args.get("parameters") if isinstance(args.get("parameters"), Mapping) else None,
            test_cases=args.get("test_cases") if isinstance(args.get("test_cases"), Sequence) else None,
            workspace_root=ws_root,
            timeout_s=float(args.get("timeout_s") or 4.5),
            require_non_echo=True if args.get("require_non_echo") is None else bool(args.get("require_non_echo")),
        )
        ok = bool(res.get("ok"))
        summary = f"compile_and_verify_skill({res.get('name', '')}): {'ok' if ok else res.get('stage', 'failed')}"
        return ToolResult(ok=ok, output=json.dumps(res, ensure_ascii=False), summary=summary, is_dev_tool=True)

    registry.register(
        ToolSpec(
            name="compile_and_verify_skill",
            description="Compile a declarative skill_spec or Python tool module and verify real input-varying non-echo execution inside LabBench containment.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Tool slug/name."},
                    "description": {"type": ["string", "null"], "description": "Tool description."},
                    "code": {"type": ["string", "null"], "description": "Executable Python source defining run(args, ctx)."},
                    "skill_spec": {"type": ["object", "null"], "description": "Declarative skill specification."},
                    "parameters": {"type": ["object", "null"], "description": "Optional JSON Schema parameters."},
                    "test_cases": {"type": ["array", "null"], "description": "Optional behavioral test cases."},
                    "timeout_s": {"type": ["number", "null"], "description": "Timeout in seconds (0.1..4.9)."},
                    "require_non_echo": {"type": ["boolean", "null"], "description": "Reject echo/static outputs (default true)."},
                },
                "required": ["name"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_compile_and_verify_skill,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="executable_compiler",
        )
    )
