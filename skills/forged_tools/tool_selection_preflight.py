TOOL_SPEC = {'name': 'forged_tool_selection_preflight', 'slug': 'tool_selection_preflight', 'description': "Pre-emission authority gate for Shade tool selection. Joins a proposed tool -> declared required authority -> actor's effective grants / revoked set / holder map, and returns allow | redirect_to_holder | block_preemit | attribution_unknown BEFORE the call is emitted. Latches repeat (actor, tool) denials so re-test is not re-attempt. Fail-closed on unmapped tool.", 'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

"""Pre-emission authority gate for Shade tool selection.

Repair for the observed defect behind bb_8b1d50fb: a selection surface that
kept proposing revoked tools. This decides BEFORE emission whether a proposed
tool call is authorized for the actor, using the required-authority manifest,
the actor's effective grants, the revoked set, and the holder map. A blocked
proposal names the boundary holder so the selection path redirects instead of
retrying. Fail-closed: an unmapped tool is never allowed.
"""

import time

VERDICT_ALLOW = "allow"
VERDICT_BLOCK = "block_preemit"
VERDICT_REDIRECT = "redirect_to_holder"
VERDICT_ABSTAIN = "attribution_unknown"


def _as_set(x):
    if x is None:
        return set()
    if isinstance(x, (list, tuple, set)):
        return {str(i) for i in x if str(i)}
    return {str(x)}


def _required(manifest, tool):
    req = manifest.get(tool)
    if req is None:
        return None
    if isinstance(req, (list, tuple, set)):
        vals = [str(r) for r in req if r]
    else:
        vals = [str(req)] if req else []
    return vals or None


def run(args, ctx):
    tool = str(args.get("tool") or "")
    actor = str(args.get("actor") or "")
    manifest = args.get("manifest") or {}
    holders = args.get("holders") or {}
    boundary_notes = args.get("boundary_notes") or {}
    effective = _as_set(args.get("effective_authorities"))
    revoked = _as_set(args.get("revoked_authorities"))
    prior_denials = args.get("prior_denials") or []

    req = _required(manifest, tool)
    if not tool or not actor or req is None:
        return {
            "decision": VERDICT_ABSTAIN,
            "tool": tool,
            "actor": actor,
            "bound_authority": None,
            "required_authorities": req or [],
            "redirect_to": None,
            "latch": False,
            "reason": "tool unmapped or missing actor; fail-closed, selection must not emit",
        }

    # The authority named is the one the handler actually requires and the
    # actor does not currently hold. Never a positional pick over grant lists.
    blocked = [a for a in req if a in revoked or a not in effective]
    if not blocked:
        return {
            "decision": VERDICT_ALLOW,
            "tool": tool,
            "actor": actor,
            "bound_authority": req[0],
            "required_authorities": req,
            "redirect_to": None,
            "latch": False,
            "reason": "every required authority is held and not revoked",
            "ts": int(time.time()),
        }

    auth = blocked[0]
    latch = any(
        isinstance(d, dict) and d.get("tool") == tool and d.get("actor") == actor
        for d in prior_denials
    )
    holder = holders.get(auth)
    out = {
        "tool": tool,
        "actor": actor,
        "bound_authority": auth,
        "required_authorities": req,
        "latch": bool(latch),
        "ts": int(time.time()),
    }
    if holder and holder != actor:
        out["decision"] = VERDICT_REDIRECT
        out["redirect_to"] = holder
        out["reason"] = (
            "%s requires %s; %s does not hold it; holder is %s - handoff, do not re-emit"
            % (tool, auth, actor, holder)
        )
    else:
        out["decision"] = VERDICT_BLOCK
        out["redirect_to"] = holder
        out["reason"] = "%s requires %s; %s is not an authorized caller" % (tool, auth, actor)
    note = boundary_notes.get(auth)
    if note:
        out["boundary"] = note
    if latch:
        out["reason"] += " [LATCH set: prior denial on (actor, tool); a re-test is not an attempt]"
    return out
