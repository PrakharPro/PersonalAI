TOOL_SPEC = {'name': 'forged_authority_blame_resolver', 'slug': 'authority_blame_resolver', 'description': 'Attribute AUTHORITY_REVOKED denials to the authority a handler actually requires via tool->required_authority manifest join, fail-closed to attribution_unknown instead of positional eff_auths[-1]; collapses repeat denials across review turns into single incidents.', 'parameters': {'type': 'object', 'properties': {'manifest': {'type': 'object', 'description': 'Map of invoked tool name -> required authority (string or list).', 'properties': {}, 'required': [], 'additionalProperties': False}, 'events': {'type': 'array', 'items': {'type': 'object', 'properties': {'tool': {'type': 'string'}, 'actor': {'type': 'string'}, 'turn': {'type': 'integer'}, 'effective_authorities': {'type': 'array', 'items': {'type': 'string'}}, 'revoked_authorities': {'type': 'array', 'items': {'type': 'string'}}}, 'required': ['tool'], 'additionalProperties': False}}}, 'required': ['manifest', 'events'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

"""Resolve AUTHORITY_REVOKED blame by joining the invoked tool to its declared
required authority. Replaces positional fallback (abused_auth = eff_auths[-1]).

Rules:
  - tool not in manifest            -> verdict=attribution_unknown, no blame target
  - manifest entry ambiguous        -> verdict=attribution_unknown
  - required auth never held        -> verdict=attribution_unknown (refusal, not abuse)
  - required auth held & not revoked-> verdict=attribution_unknown (inconsistent denial)
  - required auth held & revoked    -> verdict=valid_revocation, blamed_authority=required
Repeated observations of the same actor+blamed authority collapse into ONE incident;
a retry loop exists only if more than one distinct tool hits the same gate.
"""


def _norm_manifest(manifest):
    out = {}
    if isinstance(manifest, dict):
        for tool, auth in manifest.items():
            if isinstance(auth, (list, tuple, set)):
                vals = [str(a).strip().lower() for a in auth if str(a).strip()]
                if vals:
                    out[str(tool).strip().lower()] = vals
            elif auth is not None and str(auth).strip():
                out[str(tool).strip().lower()] = [str(auth).strip().lower()]
    return out


def _norm_list(values):
    return [str(a).strip().lower() for a in (values or []) if str(a).strip()]


def run(args, ctx):
    manifest = _norm_manifest(args.get("manifest") or {})
    events = args.get("events") or []
    records = []
    incidents = {}

    for idx, ev in enumerate(events):
        tool = str(ev.get("tool", "")).strip().lower()
        actor = str(ev.get("actor", "")).strip().lower() or "unknown"
        eff = _norm_list(ev.get("effective_authorities"))
        revoked = _norm_list(ev.get("revoked_authorities"))
        required = manifest.get(tool)

        rec = {
            "turn": ev.get("turn", idx + 1),
            "tool": tool,
            "actor": actor,
            "required_authorities": list(required) if required else [],
            "blamed_authority": None,
            "blame_permitted": False,
        }

        if not required:
            rec.update(verdict="attribution_unknown",
                       reason="tool not declared in authority manifest; no blame target")
        elif len(required) > 1:
            rec.update(verdict="attribution_unknown",
                       reason="ambiguous manifest: multiple required authorities")
        else:
            req = required[0]
            if req not in eff:
                rec.update(verdict="attribution_unknown",
                           reason="required authority '%s' never held by actor; refusal without blame target" % req)
            elif req not in revoked:
                rec.update(verdict="attribution_unknown",
                           reason="required authority '%s' held and not revoked; denial inconsistent" % req)
            else:
                rec.update(verdict="valid_revocation",
                           blamed_authority=req,
                           blame_permitted=True,
                           reason="required authority '%s' was held and revoked" % req)

        if rec["blamed_authority"]:
            key = (actor, rec["blamed_authority"])
            inc = incidents.setdefault(key, {
                "actor": actor,
                "blamed_authority": rec["blamed_authority"],
                "tools": set(),
                "turns": [],
                "observations": 0,
            })
            inc["tools"].add(tool)
            inc["turns"].append(rec["turn"])
            inc["observations"] += 1

        records.append(rec)

    incident_list = []
    retry_loop = False
    for inc in incidents.values():
        tools = sorted(inc["tools"])
        if len(tools) > 1:
            retry_loop = True
        incident_list.append({
            "actor": inc["actor"],
            "blamed_authority": inc["blamed_authority"],
            "tools": tools,
            "turns": inc["turns"],
            "observations": inc["observations"],
            "class": "retry_loop" if len(tools) > 1 else "single_incident_repeated_observations",
        })

    if not incident_list:
        incident_class = "no_blame_targets"
    elif retry_loop:
        incident_class = "retry_loop"
    elif len(incident_list) == 1:
        incident_class = "single_incident_repeated_observations"
    else:
        incident_class = "multiple_independent_incidents"

    summary = {
        "events": len(records),
        "records": len(records),
        "valid_revocations": sum(1 for r in records if r["verdict"] == "valid_revocation"),
        "attribution_unknown": sum(1 for r in records if r["verdict"] == "attribution_unknown"),
        "incidents": incident_list,
        "incident_class": incident_class,
        "retry_loop": retry_loop,
        "escalation_eligible": len(incident_list),
        "blamed_authorities": sorted({i["blamed_authority"] for i in incident_list}),
    }
    return {"records": records, "summary": summary}
