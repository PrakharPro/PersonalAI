TOOL_SPEC = {'name': 'forged_handoff_contract_guard', 'slug': 'handoff_contract_guard', 'description': 'Pre-emission validator for shade_handoff invocations: rejects foreign keys, enforces the closed 5-field contract, and refuses to certify a handoff without a pre-mutation checkpoint ref plus a one-line token receipt.', 'parameters': {'type': 'object', 'properties': {'payload': {'type': 'object', 'description': 'Proposed shade_handoff argument object', 'properties': {}, 'required': [], 'additionalProperties': False}, 'checkpoint_ref': {'type': 'string', 'description': 'Pre-mutation checkpoint identifier'}, 'token_receipt_line': {'type': 'string', 'description': 'One-line token receipt for the handoff attempt'}, 'require_checkpoint': {'type': 'boolean'}, 'require_receipt': {'type': 'boolean'}}, 'required': ['payload'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

"""handoff_contract_guard - pre-emission gate for shade_handoff invocations.

Closed contract: target_shade_id, task (required) + caller_id, reason, blackboard_id (optional).
Anything else is a schema violation and is rejected BEFORE emission.
No certification without a pre-mutation checkpoint ref and a one-line token receipt.
"""

ALLOWED = {"target_shade_id", "task", "caller_id", "reason", "blackboard_id"}
REQUIRED = ("target_shade_id", "task")


def _clean_id(v):
    return isinstance(v, str) and v.strip().lstrip("@").strip() != ""


def run(args, ctx):
    payload = args.get("payload")
    require_checkpoint = args.get("require_checkpoint", True)
    require_receipt = args.get("require_receipt", True)

    violations = []

    if not isinstance(payload, dict):
        return {
            "allow": False,
            "violations": ["payload_not_object"],
            "canonical_payload": None,
            "preconditions": {"checkpoint": False, "token_receipt": False},
            "verdict": "BLOCK_PREEMIT",
        }

    for k in sorted(payload.keys()):
        if k not in ALLOWED:
            violations.append("foreign_key:%s" % k)

    for k in REQUIRED:
        v = payload.get(k)
        if not isinstance(v, str) or not v.strip():
            violations.append("missing_or_empty:%s" % k)

    for k in ("target_shade_id", "caller_id"):
        v = payload.get(k)
        if v is not None:
            if not _clean_id(v):
                violations.append("noncanonical_id:%s" % k)
            elif " " in v.strip() or "@" in v.strip()[1:]:
                violations.append("noncanonical_id:%s" % k)

    for k in ("reason", "blackboard_id"):
        v = payload.get(k)
        if v is not None and not isinstance(v, str):
            violations.append("wrong_type:%s" % k)

    canonical = {
        k: payload[k].strip() if isinstance(payload[k], str) else payload[k]
        for k in ALLOWED
        if k in payload and payload[k] is not None
    }

    ckpt = args.get("checkpoint_ref")
    receipt = args.get("token_receipt_line")
    has_ckpt = isinstance(ckpt, str) and ckpt.strip() != ""
    has_receipt = isinstance(receipt, str) and receipt.strip() != ""

    if require_checkpoint and not has_ckpt:
        violations.append("missing_checkpoint_ref")
    if require_receipt and not has_receipt:
        violations.append("missing_token_receipt")

    if has_receipt and receipt.count("\n") > 1:
        violations.append("receipt_not_one_line")

    allow = len(violations) == 0

    return {
        "allow": allow,
        "verdict": "ALLOW" if allow else "BLOCK_PREEMIT",
        "violations": violations,
        "canonical_payload": canonical if allow else None,
        "rejected_payload": payload,
        "preconditions": {"checkpoint": has_ckpt, "token_receipt": has_receipt},
        "checkpoint_ref": ckpt if has_ckpt else None,
        "token_receipt_line": receipt.strip() if has_receipt else None,
    }
