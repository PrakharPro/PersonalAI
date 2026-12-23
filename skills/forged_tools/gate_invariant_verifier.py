TOOL_SPEC = {'name': 'forged_gate_invariant_verifier', 'slug': 'gate_invariant_verifier', 'description': 'Read-only static pre-apply guard for L-2 D1/D2: proves the admissibility gate sits above every consequence emitter (I1/I4), that _IMPORT_FP is write-once via setdefault (I3), and that the gate is fail-closed (I2); emits the def-line map as file:line receipts.', 'parameters': {'type': 'object', 'properties': {'path': {'type': 'string', 'description': 'Source file to verify (absolute, or relative to the workspace).'}, 'function': {'type': 'string', 'description': 'Adjudicator function name; auto-detected when omitted.'}, 'gate_fn': {'type': 'string', 'description': 'Gate helper name, default _verdict_admissible.'}, 'consequences': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Override the consequence token list.'}}, 'required': ['path'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

"""gate_invariant_verifier — read-only static pre-apply guard for L-2 D1/D2.

A patch that mints an oversight verdict can void its own invariant by landing one
consequence line ABOVE the admissibility gate. That cannot be proven by running the
suite: the defect IS the ordering, and the suite runs after the write. So this scans
the candidate source instead — comment-stripped, never imported, never written.

Checks
  I1  the gate call precedes every consequence emitter in the adjudicator
  I2  the gate is fail-closed (except -> ok = False -> adjudication = INADMISSIBLE)
  I3  _IMPORT_FP is write-once (globals().setdefault, never a bare assignment)
  I4  no latch write sits above the gate
Emits the def-line map so file:line receipts are read off the file, not a template.
"""
import hashlib
import re
from pathlib import Path

_DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+(\w+)\s*\(")

DEFAULT_CONSEQUENCES = (
    "strip", "censure", "remediation", "edict", "latch",
    "mark_audited", "record_oversight_report", "apply_discipline",
)


def _strip_comments(lines):
    # conservative: first '#' on the line. A '#' inside a string literal truncates
    # that line's scan, which can only ever HIDE a consequence, so the caller
    # should treat a clean verdict as "no evidence of a violation", not proof.
    return [ln.split("#", 1)[0] for ln in lines]


def _def_map(code, total):
    defs = []
    for i, ln in enumerate(code):
        m = _DEF.match(ln)
        if not m:
            continue
        indent = len(m.group(1))
        end = total
        for j in range(i + 1, total):
            if not code[j].strip():
                continue
            if len(code[j]) - len(code[j].lstrip()) <= indent:
                end = j  # 0-based index j == 1-based last line of the block
                break
        defs.append({"name": m.group(2), "line": i + 1, "end_line": end})
    return defs


def _consequence_re(tokens):
    rx = "|".join(re.escape(t) for t in tokens)
    return re.compile(r"\b(?:" + rx + r")\w*\s*(?:\(|\[|\+=|=(?!=))", re.IGNORECASE)


def run(args, ctx=None):
    args = args or {}
    path = args.get("path")
    if not path:
        return {"ok": False, "error": "path is required"}
    p = Path(str(path))
    if not p.is_absolute():
        base = None
        for k in ("workspace_path", "workspace", "cwd"):
            try:
                base = (ctx or {}).get(k)
            except Exception:
                base = None
            if base:
                break
        if base:
            p = Path(str(base)) / p
    if not p.exists():
        return {"ok": False, "error": "file not found: %s" % p}

    raw = p.read_bytes()
    lines = raw.decode("utf-8", "replace").splitlines()
    code = _strip_comments(lines)
    total = len(code)
    defs = _def_map(code, total)

    gate_fn = args.get("gate_fn") or "_verdict_admissible"
    tokens = tuple(args.get("consequences") or DEFAULT_CONSEQUENCES)
    crx = _consequence_re(tokens)
    gpat = re.compile(r"\b" + re.escape(gate_fn) + r"\s*\(")

    target = None
    if args.get("function"):
        target = next((d for d in defs if d["name"] == args["function"]), None)
    if target is None:
        for d in defs:
            for i in range(d["line"] - 1, d["end_line"]):
                if gpat.search(code[i]) and not _DEF.match(code[i]):
                    target = d
                    break
            if target:
                break
    if target is None:
        return {"ok": False, "error": "no function calls %s" % gate_fn,
                "file": str(p), "defs": defs}

    gate_lines = [i + 1 for i in range(target["line"] - 1, target["end_line"])
                  if gpat.search(code[i]) and not _DEF.match(code[i])]
    if not gate_lines:
        return {"ok": False, "error": "gate call not found inside %s" % target["name"],
                "target": target, "file": str(p), "defs": defs}
    first_gate = min(gate_lines)

    hits = []
    for i in range(target["line"] - 1, target["end_line"]):
        m = crx.search(code[i])
        if m:
            hits.append({"line": i + 1, "token": m.group(0).strip()})
    above = [h for h in hits if h["line"] < first_gate]
    latch_above = [h for h in above if h["token"].lower().startswith("latch")]

    compliant_import = any("setdefault" in code[i] and "_IMPORT_FP" in code[i]
                           for i in range(total))
    bare_assign = [i + 1 for i, ln in enumerate(code)
                   if re.match(r"^\s*_IMPORT_FP\s*=", ln) and "setdefault" not in ln]

    gate_def = next((d for d in defs if d["name"] == gate_fn), None)
    gate_body = "\n".join(code[gate_def["line"] - 1:gate_def["end_line"]]) if gate_def else ""
    i2 = ("except" in gate_body and "INADMISSIBLE" in gate_body
          and re.search(r"ok\s*=\s*False", gate_body) is not None)

    violations = []
    if above:
        violations.append("I1: consequence(s) above gate: %s" % above)
    if latch_above:
        violations.append("I4: latch write above gate: %s" % latch_above)
    if not compliant_import:
        violations.append("I3: globals().setdefault('_IMPORT_FP', ...) anchor missing")
    if bare_assign:
        violations.append("I3: bare _IMPORT_FP assignment at line(s) %s (reload-laundrable)" % bare_assign)
    if not i2:
        violations.append("I2: gate %s is not provably fail-closed" % gate_fn)

    return {
        "ok": not violations,
        "file": str(p),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "lines": total,
        "adjudicator": {"name": target["name"], "line": target["line"],
                        "end_line": target["end_line"]},
        "gate_call_lines": gate_lines,
        "consequences_above_gate": above,
        "all_consequences": hits,
        "defs": defs,
        "violations": violations,
        "receipt": "%s:%d" % (p, target["line"]),
    }
