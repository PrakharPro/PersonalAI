TOOL_SPEC = {'name': 'forged_provenance_disclosure', 'slug': 'provenance_disclosure', 'description': 'READ-ONLY hash-verifiable provenance disclosure: joins an Accord meeting record (data/shade_conclaves.jsonl) to audit rows (data/celestia_audit.jsonl) and to on-disk forged-tool source bytes, emitting per-action records (action_id, expected_hash, recomputed_digest, artifact_sha256, MATCH/MISMATCH/ABSENT) plus a canonical self-digest. Writes nothing.', 'parameters': {'type': 'object', 'properties': {'mode': {'type': 'string', 'description': 'probe|disclose'}, 'meeting_id': {'type': 'string'}, 'workspace': {'type': 'string'}, 'action_ids': {'items': {'type': 'string'}, 'type': 'array'}}, 'required': [], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

import hashlib, json, os, re, glob, time

WS_DEFAULT = r"C:\Users\hp\Downloads\Personal AI"
HEX64 = re.compile(r'[0-9a-fA-F]{64}')
IDPAT = re.compile(r'\b(?:act|action|tool|forge)_[A-Za-z0-9_\-]{3,64}\b')


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _canon(o):
    return hashlib.sha256(json.dumps(o, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _scan(path, needle_set):
    hits, meta = [], {"path": path, "exists": os.path.exists(path), "lines": 0, "parse_errors": 0, "bytes": 0}
    if not meta["exists"]:
        return hits, meta
    meta["bytes"] = os.path.getsize(path)
    with open(path, "rb") as f:
        for i, raw in enumerate(f):
            meta["lines"] += 1
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:
                meta["parse_errors"] += 1
                continue
            blob = s.decode("utf-8", "replace")
            if any(n and n in blob for n in needle_set):
                hits.append((i, obj))
    return hits, meta


def _hashes_in(obj):
    out = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(v, str) and HEX64.fullmatch(v.strip()):
                    out.append((k, v.strip().lower()))
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def _tool_index(ws):
    idx = {}
    for p in sorted(glob.glob(os.path.join(ws, "skills", "forged_tools", "*.py"))):
        try:
            b = open(p, "rb").read()
            st = os.stat(p)
            idx[os.path.basename(p)] = {
                "path": p, "sha256": _sha(b), "bytes": st.st_size,
                "mtime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime)),
            }
        except Exception as e:
            idx[os.path.basename(p)] = {"path": p, "error": str(e)}
    return idx


def run(args, ctx):
    args = args or {}
    ws = args.get("workspace") or WS_DEFAULT
    mid = args.get("meeting_id") or "mtg_b17b7182"
    mode = args.get("mode") or "probe"
    concl = os.path.join(ws, "data", "shade_conclaves.jsonl")
    audit = os.path.join(ws, "data", "celestia_audit.jsonl")

    chits, cmeta = _scan(concl, [mid])
    text = " ".join(json.dumps(o, default=str) for _, o in chits)
    cand = sorted(set(IDPAT.findall(text)) | set(args.get("action_ids") or []))
    needles = {mid} | set(cand)
    ahits, ameta = _scan(audit, needles) if cand else ([], {"path": audit, "exists": os.path.exists(audit), "lines": 0})
    tools = _tool_index(ws)

    if mode == "probe":
        return {
            "ok": True, "mode": "probe",
            "conclave": {"exists": cmeta["exists"], "lines": cmeta["lines"], "parse_errors": cmeta["parse_errors"],
                         "bytes": cmeta["bytes"], "hits": len(chits),
                         "keys": sorted(chits[0][1].keys()) if chits else []},
            "candidate_ids": cand[:20],
            "audit": {"exists": ameta.get("exists"), "lines": ameta.get("lines"), "hits": len(ahits),
                      "keys": sorted(ahits[0][1].keys()) if ahits else []},
            "tool_count": len(tools),
            "tool_names": sorted(tools.keys()),
        }

    records = []
    for cid in cand:
        rel = [o for _, o in ahits if cid in json.dumps(o, default=str)]
        for o in rel[:4]:
            hs = _hashes_in(o)
            exp = next((h for k, h in hs if ("hash" in k.lower() or "sha" in k.lower() or "digest" in k.lower())), None)
            fname = next((k for k in tools if k.rsplit(".py", 1)[0] in json.dumps(o, default=str)), None)
            art = tools.get(fname) if fname else None
            rec = {"action_id": cid, "tool": fname, "artifact_sha256": (art or {}).get("sha256"),
                   "artifact_mtime": (art or {}).get("mtime"), "expected_hash": exp,
                   "row_keys": sorted(o.keys()), "row_digest": _canon(o)}
            if exp and art:
                rec["recomputed_digest"] = art["sha256"]
                rec["verdict"] = "MATCH" if exp == art["sha256"] else "MISMATCH"
            elif exp:
                rec["verdict"] = "ABSENT"
            else:
                rec["verdict"] = "UNMAPPED"
            records.append(rec)

    body = {"meeting_id": mid, "conclave_hits": len(chits), "candidate_ids": cand, "records": records,
            "tools": {k: {"sha256": v.get("sha256"), "mtime": v.get("mtime"), "bytes": v.get("bytes")} for k, v in tools.items()}}
    return {"ok": True, "mode": "disclose", "body": body, "disclosure_sha256": _canon(body)}
