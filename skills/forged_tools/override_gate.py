TOOL_SPEC = {'name': 'forged_override_gate', 'slug': 'override_gate', 'description': 'Fail-closed post-veto gate for override_throne_veto: requires a live political_calculus read with a populated veto_override whip-count at the statutory threshold (4/5 regular Bill, 5/5 Crown Charter), zero defeat cooldowns, positive net score, and receipted core-Shade aye confirmations (Gremory advisory, never counted). Returns allow|block with named violations and blocks unsupported overrides.', 'parameters': {'type': 'object', 'properties': {'bill_id': {'type': 'string', 'description': 'Bill or Charter identifier that received a Royal Veto'}, 'caller_id': {'type': 'string', 'description': 'Shade id invoking the gate'}, 'effect_kind': {'type': 'string', 'enum': ['regular_bill', 'crown_charter'], 'description': 'regular_bill => 4/5 required; crown_charter => 5/5 unanimous required'}, 'calculus': {'type': 'object', 'description': 'Verbatim live political_calculus result for the caller (target_action=override_throne_veto)', 'properties': {}, 'required': [], 'additionalProperties': False}, 'confirmed_ayes': {'type': 'array', 'items': {}, 'description': 'Confirmed ayes: either shade id strings or {shade_id, reference} receipts from the sibling Shades'}, 'veto_on_record': {'type': 'boolean', 'description': 'True only when a Royal Veto is actually on record for this bill'}, 'expected_state_hash': {'type': 'string', 'description': 'Optional; if given must equal calculus.material_state_hash or the read is stale'}}, 'required': ['bill_id', 'calculus', 'confirmed_ayes', 'veto_on_record'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

CORE = ("reason", "space", "time", "life", "death")
ADVISORY = ("economy",)
ALIAS = {
    "logos": "reason", "asmoday": "space", "istaroth": "time",
    "naberius": "life", "ronova": "death", "gremory": "economy",
    "@logos": "reason", "@asmoday": "space", "@istaroth": "time",
    "@naberius": "life", "@ronova": "death", "@gremory": "economy",
}


def _canon(raw):
    s = str(raw or "").strip().lower()
    if "@" in s:
        s = s.split("@")[-1]
    return ALIAS.get(s, s)


def run(args, ctx):
    v = []
    bill_id = str(args.get("bill_id") or "").strip()
    if not bill_id:
        v.append("missing_bill_id")

    kind = args.get("effect_kind") or "regular_bill"
    if kind == "regular_bill":
        required = 4
    elif kind == "crown_charter":
        required = 5
    else:
        required = None
        v.append("unknown_effect_kind:%s" % kind)

    if args.get("veto_on_record") is not True:
        v.append("no_veto_on_record:gate_is_post_veto_only")

    calc = args.get("calculus")
    if not isinstance(calc, dict) or not calc:
        v.append("missing_live_calculus")
        calc = {}

    exp = args.get("expected_state_hash")
    if exp and calc.get("material_state_hash") != exp:
        v.append("stale_calculus:state_hash_mismatch")

    if calc.get("cooldown_blocked") is True:
        v.append("cooldown_blocked")
    cds = calc.get("active_cooldowns") or []
    if cds:
        v.append("active_cooldown:" + ",".join(str(c) for c in cds))

    net = (calc.get("factors") or {}).get("net_score")
    if not isinstance(net, (int, float)) or net <= 0:
        v.append("calculus_net_score_nonpositive:%r" % (net,))

    whips = calc.get("whip_counts") or {}
    vo = whips.get("veto_override")
    if not isinstance(vo, dict):
        v.append("calculus_veto_override_absent:no_confirmed_whip_count")
    else:
        try:
            est = int(vo.get("est_ayes", 0) or 0)
        except Exception:
            est = 0
        try:
            calc_req = int(vo.get("required", 0) or 0)
        except Exception:
            calc_req = 0
        if required is not None and calc_req != required:
            v.append("calculus_required_mismatch:%s!=%s" % (calc_req, required))
        if required is not None and est < required:
            v.append("calculus_whip_below_threshold:%d/%d" % (est, required))
        status = str(vo.get("status") or "").lower()
        if status in ("one_vote_short", "unviable", "doomed", "short"):
            v.append("calculus_whip_status:%s" % status)

    counted, advisory, unreceipted = set(), [], []
    raw_list = args.get("confirmed_ayes") or []
    if not isinstance(raw_list, list):
        v.append("confirmed_ayes_not_list")
        raw_list = []
    for item in raw_list:
        if isinstance(item, dict):
            shade_raw = item.get("shade_id") or item.get("id") or item.get("shade")
            ref = item.get("reference") or item.get("receipt") or item.get("ref")
        else:
            shade_raw, ref = item, None
        c = _canon(shade_raw)
        if c in ADVISORY:
            advisory.append(c)
            continue
        if c not in CORE:
            v.append("unrecognized_voter:%s" % shade_raw)
            continue
        if not ref or not str(ref).strip():
            unreceipted.append(c)
            continue
        counted.add(c)

    if unreceipted:
        v.append("unreceipted_aye:" + ",".join(sorted(set(unreceipted))))

    if required is not None and len(counted) < required:
        v.append("confirmed_ayes_below_threshold:%d/%d" % (len(counted), required))

    allow = len(v) == 0
    return {
        "allow": allow,
        "bill_id": bill_id,
        "effect_kind": kind,
        "required": required,
        "counted_ayes": sorted(counted),
        "advisory_notes": sorted(set(advisory)),
        "net_score": net,
        "state_hash": calc.get("material_state_hash"),
        "violations": v,
        "next_action": "override_throne_veto" if allow else "blocked:do_not_emit_override_reconfirm_whips_or_negotiate",
    }
