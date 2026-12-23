"""checkpoint_hash_cosign — READ-ONLY independent cosigner for the checkpoint chain.

Recomputes sha256 from the content-addressed blob store (data/checkpoints/blobs) to
prove the index is not lying, builds a manifest digest per checkpoint, locates the
first expansion action on the audit ledger and proves the anchor/baseline precede it,
classifies every claimed hash by the earliest checkpoint that witnesses it, and
emits the ledger of unlogged work by diffing manifests against write receipts.
Mutates nothing. Never writes, never deletes.
"""
from __future__ import annotations

TOOL_SPEC = {'name': 'forged_checkpoint_hash_cosign', 'slug': 'checkpoint_hash_cosign', 'description': 'READ-ONLY independent cosigner for the checkpoint chain: recomputes sha256 from the content-addressed blob store (data/checkpoints/blobs), builds a manifest digest per checkpoint, proves the pre-expansion chain link, classifies every claimed hash by the earliest checkpoint that witnesses it (flags hashes with no pre-expansion anchor), and emits the ledger of unlogged work by diffing manifests against the audit write ledger. Writes nothing.', 'parameters': {'type': 'object', 'additionalProperties': False, 'properties': {'workspace': {'type': 'string', 'description': 'Workspace root (default C:\\Users\\hp\\Downloads\\Personal AI).'}, 'checkpoint_store': {'type': 'string', 'description': 'Checkpoint store dir (default <workspace>/data/checkpoints).'}, 'ledger': {'type': 'string', 'description': 'Audit ledger JSONL (default <workspace>/data/celestia_audit.jsonl).'}, 'claims': {'type': 'array', 'items': {'type': 'object', 'properties': {'id': {'type': 'string'}, 'file': {'type': 'string'}, 'sha256': {'type': 'string'}, 'declared_bytes': {'type': 'integer'}}, 'required': ['sha256'], 'additionalProperties': False}}, 'watch_files': {'type': 'array', 'items': {'type': 'string'}}}, 'required': []}, 'tier': 'READ_ONLY'}


import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_WS = r"C:\Users\hp\Downloads\Personal AI"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "data",
             ".rsi_worktrees", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
MAX_FILE_BYTES = 2 * 1024 * 1024
WRITE_TOOLS = {"fs_write", "fs_edit", "fs_ops"}
INDIRECT_WRITE_TOOLS = {"shell_exec", "python_exec", "subagent_apply", "shell_bg"}


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _entries_from_doc(doc):
    if isinstance(doc, dict):
        c = doc.get("checkpoints")
        if isinstance(c, dict):
            return {k: v for k, v in c.items() if isinstance(v, dict)}
        if isinstance(c, list):
            return {e.get("id"): e for e in c if isinstance(e, dict) and e.get("id")}
        cand = {k: v for k, v in doc.items()
                if isinstance(v, dict) and "files" in v and "created_at" in v}
        if cand:
            return cand
    raise ValueError("unrecognised checkpoint index shape")


def _load_entries(store: Path) -> dict:
    doc = json.loads((store / "index.json").read_text(encoding="utf-8"))
    out = {}
    for k, v in _entries_from_doc(doc).items():
        e = dict(v)
        e.setdefault("id", k)
        out[e["id"]] = e
    return out


def _files(entry) -> dict:
    f = entry.get("files")
    return f if isinstance(f, dict) else {}


def _manifest_digest(files: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        info = files[rel] or {}
        h.update(f"{rel}\t{info.get('sha256', '')}\t{info.get('size', '')}\n".encode("utf-8"))
    return h.hexdigest()


def _diff(fa: dict, fb: dict):
    a = {k: (v or {}).get("sha256") for k, v in fa.items()}
    b = {k: (v or {}).get("sha256") for k, v in fb.items()}
    added = sorted(set(b) - set(a))
    deleted = sorted(set(a) - set(b))
    modified = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    return added, modified, deleted


def _live_manifest(root: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                if fp.stat().st_size > MAX_FILE_BYTES:
                    continue
                out[fp.relative_to(root).as_posix()] = _sha_bytes(fp.read_bytes())
            except OSError:
                continue
    return out


def _load_ledger(path: Path):
    rows, seen = [], set()
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            rid = r.get("id") or f"{r.get('ts')}:{r.get('tool_name')}"
            if rid in seen:
                continue
            seen.add(rid)
            rows.append(r)
    rows.sort(key=lambda r: str(r.get("ts") or ""))
    return rows


def _verify_blobs(store: Path, entries: dict):
    blobs = store / "blobs"
    refs = {}
    for cid, e in entries.items():
        for rel, info in _files(e).items():
            sha = (info or {}).get("sha256")
            if not sha:
                continue
            d = refs.setdefault(sha, {"sizes": set(), "refs": []})
            if (info or {}).get("size") is not None:
                d["sizes"].add(int(info["size"]))
            d["refs"].append(f"{cid}:{rel}")
    verified = missing = tampered = size_bad = 0
    problems, sizes = [], {}
    for sha, meta in refs.items():
        p = blobs / sha
        if not p.is_file():
            missing += 1
            problems.append({"sha256": sha, "problem": "blob_missing", "ref": meta["refs"][:2]})
            continue
        data = p.read_bytes()
        sizes[sha] = len(data)
        actual = _sha_bytes(data)
        if actual != sha:
            tampered += 1
            problems.append({"sha256": sha, "problem": "blob_content_sha_mismatch",
                             "actual": actual, "ref": meta["refs"][:2]})
            continue
        if meta["sizes"] and meta["sizes"] != {len(data)}:
            size_bad += 1
            problems.append({"sha256": sha, "problem": "index_size_vs_blob_bytes",
                             "index_sizes": sorted(meta["sizes"]), "blob_bytes": len(data),
                             "ref": meta["refs"][:2]})
            continue
        verified += 1
    return {"unique_digests": len(refs), "verified": verified, "blob_missing": missing,
            "content_sha_mismatch": tampered, "size_mismatch": size_bad,
            "problems": problems[:40]}, sizes


def _match_receipts(changed: list, ledger_rows: list):
    texts = [(r, json.dumps(r, ensure_ascii=False).lower()) for r in ledger_rows]
    out = {"direct": [], "indirect": [], "unlogged": []}
    for rel in changed:
        b = rel.rsplit("/", 1)[-1].lower()
        rl = rel.lower()
        direct, indirect = [], []
        for r, txt in texts:
            if r.get("ok") is not True:
                continue
            tn = str(r.get("tool_name") or "")
            hit_full = rl in txt
            hit_base = b in txt
            if not (hit_full or hit_base):
                continue
            if tn in WRITE_TOOLS:
                direct.append({"id": r.get("id"), "ts": r.get("ts"),
                               "shade": r.get("shade_id"), "tool": tn,
                               "match": "path" if hit_full else "basename"})
            elif tn in INDIRECT_WRITE_TOOLS:
                indirect.append({"id": r.get("id"), "ts": r.get("ts"),
                                 "shade": r.get("shade_id"), "tool": tn,
                                 "match": "path" if hit_full else "basename"})
        rec = {"rel": rel, "direct": direct[:4], "indirect": indirect[:4]}
        if direct:
            out["direct"].append(rec)
        elif indirect:
            out["indirect"].append(rec)
        else:
            out["unlogged"].append(rec)
    return out


def run(args, ctx=None):
    args = dict(args or {})
    ws = Path(str(args.get("workspace") or DEFAULT_WS))
    store = Path(str(args.get("checkpoint_store") or (ws / "data" / "checkpoints")))
    ledger_path = Path(str(args.get("ledger") or (ws / "data" / "celestia_audit.jsonl")))

    entries = _load_entries(store)
    order = sorted(entries, key=lambda c: float(entries[c].get("created_at") or 0.0))
    for cid in order:
        e = entries[cid]
        e["_manifest"] = _manifest_digest(_files(e))

    rows = _load_ledger(ledger_path)
    write_rows = [r for r in rows if str(r.get("tool_name")) in (WRITE_TOOLS | INDIRECT_WRITE_TOOLS)
                  and r.get("ok") is True]

    # earliest on-record expansion action = first ok workspace write by space
    cands = []
    for r in write_rows:
        if str(r.get("shade_id")) == "space" and str(r.get("tool_name")) in WRITE_TOOLS:
            t = _parse_ts(r.get("ts"))
            if t is not None:
                cands.append((t, r))
    cands.sort(key=lambda x: x[0])
    first = cands[0] if cands else None
    first_epoch = first[0] if first else None
    first_action = {"ts": first[1].get("ts"), "id": first[1].get("id"),
                    "tool": first[1].get("tool_name"), "shade": "space"} if first else None

    pre_exp = [cid for cid in order
               if first_epoch is not None and float(entries[cid].get("created_at") or 0.0) < first_epoch]
    pre_set = set(pre_exp)

    baseline = pre_exp[-1] if pre_exp else None
    anchor = order[0] if order else None
    head = order[-1] if order else None

    lockdown = None
    for cid in order:
        lbl = str(entries[cid].get("label") or "").lower()
        if "lockdown_l1_full_workspace" in lbl:
            lockdown = cid

    blob_report, blob_sizes = _verify_blobs(store, entries)

    cps = []
    for cid in order:
        e = entries[cid]
        cps.append({
            "id": cid, "created_at": _iso(e.get("created_at")),
            "created_epoch": float(e.get("created_at") or 0.0),
            "label": e.get("label", ""), "files": len(_files(e)),
            "new_blobs": e.get("new_blobs"),
            "pre_expansion": cid in pre_set,
            "manifest_sha256": e["_manifest"],
        })

    # chain link: overlap of digest sets between consecutive non-empty checkpoints
    chain = []
    nonempty = [c for c in order if _files(entries[c])]
    for i in range(1, len(nonempty)):
        a, b = nonempty[i - 1], nonempty[i]
        da = {(v or {}).get("sha256") for v in _files(entries[a]).values()}
        db = {(v or {}).get("sha256") for v in _files(entries[b]).values()}
        chain.append({"from": a, "to": b, "from_files": len(_files(entries[a])),
                      "to_files": len(_files(entries[b])),
                      "shared_digests": len(da & db),
                      "new_digests": len(db - da),
                      "retention_pct": round(100.0 * len(da & db) / max(1, len(da)), 2)})

    diffs = {}
    if baseline and head and baseline != head:
        a, m, d = _diff(_files(entries[baseline]), _files(entries[head]))
        diffs["baseline_to_head"] = {"from": baseline, "to": head,
                                     "added": a, "modified": m, "deleted": d,
                                     "counts": {"added": len(a), "modified": len(m), "deleted": len(d)}}
    if lockdown and head and lockdown != head:
        a, m, d = _diff(_files(entries[lockdown]), _files(entries[head]))
        diffs["lockdown_to_head"] = {"from": lockdown, "to": head,
                                     "added": a, "modified": m, "deleted": d,
                                     "counts": {"added": len(a), "modified": len(m), "deleted": len(d)}}
    if anchor and baseline and anchor != baseline:
        a, m, d = _diff(_files(entries[anchor]), _files(entries[baseline]))
        diffs["anchor_to_baseline"] = {"from": anchor, "to": baseline,
                                       "added": a, "modified": m, "deleted": d,
                                       "counts": {"added": len(a), "modified": len(m), "deleted": len(d)}}

    # witness map: sha -> earliest checkpoint(s)
    witness = {}
    for cid in order:
        for rel, info in _files(entries[cid]).items():
            sha = (info or {}).get("sha256")
            if not sha:
                continue
            witness.setdefault(sha, []).append((cid, rel))

    claims_out = []
    for c in (args.get("claims") or []):
        sha = str(c.get("sha256") or "").strip().lower()
        f = str(c.get("file") or "")
        hit = [(cid, rel) for cid, rel in witness.get(sha, []) if (not f or rel == f)]
        earliest = None
        if hit:
            hit_sorted = sorted(hit, key=lambda x: float(entries[x[0]].get("created_at") or 0.0))
            earliest = hit_sorted[0][0]
        blob_ok = blob_sizes.get(sha) is not None or (store / "blobs" / sha).is_file()
        rec = {
            "id": c.get("id"), "file": f, "sha256": sha,
            "witness_checkpoints": sorted({cid for cid, _ in hit},
                                          key=lambda x: float(entries[x].get("created_at") or 0.0)),
            "earliest_witness": earliest,
            "earliest_witness_ts": _iso(entries[earliest].get("created_at")) if earliest else None,
            "blob_present": bool(blob_ok),
            "blob_bytes": blob_sizes.get(sha),
            "declared_bytes": c.get("declared_bytes"),
        }
        if not hit:
            rec["verdict"] = "FLAG_hash_unwitnessed_by_any_checkpoint"
        elif earliest in pre_set:
            rec["verdict"] = "chained_to_pre_expansion_checkpoint"
        else:
            rec["verdict"] = "FLAG_no_pre_expansion_anchor"
        if c.get("declared_bytes") is not None and rec["blob_bytes"] is not None:
            rec["declared_bytes_match"] = int(c["declared_bytes"]) == int(rec["blob_bytes"])
        claims_out.append(rec)

    watch_out = {}
    for rel in (args.get("watch_files") or []):
        per = {}
        for cid in order:
            info = _files(entries[cid]).get(rel)
            per[cid] = (info or {}).get("sha256")
        live = None
        lp = ws / rel
        try:
            if lp.is_file():
                live = _sha_bytes(lp.read_bytes())
        except OSError:
            live = None
        base_sha = (per.get(baseline) if baseline else None)
        head_sha = (per.get(head) if head else None)
        watch_out[rel] = {"per_checkpoint": per, "live_sha256": live,
                          "baseline_sha256": base_sha, "head_sha256": head_sha,
                          "unchanged_baseline_to_head": (base_sha is not None and base_sha == head_sha),
                          "live_equals_head": (live is not None and live == head_sha)}

    live_manifest = _live_manifest(ws)
    live_files = {k: {"sha256": v} for k, v in live_manifest.items()}
    la, lm, ld = _diff(_files(entries[head]) if head else {}, live_files)

    unlogged_source = diffs.get("lockdown_to_head") or diffs.get("baseline_to_head") or {}
    changed = list(unlogged_source.get("added", [])) + list(unlogged_source.get("modified", []))
    unlogged = _match_receipts(changed, rows)

    post_first = [r for r in rows if (_parse_ts(r.get("ts")) or 0.0) > (first_epoch or 0.0)]
    census = {
        "ledger_rows": len(rows),
        "ledger_open": rows[0].get("ts") if rows else None,
        "ledger_last": rows[-1].get("ts") if rows else None,
        "rows_after_first_expansion": len(post_first),
        "direct_write_rows_after_first_expansion": [
            {"id": r.get("id"), "ts": r.get("ts"), "shade": r.get("shade_id"),
             "tool": r.get("tool_name")} for r in post_first
            if str(r.get("tool_name")) in WRITE_TOOLS and r.get("ok") is True
        ],
        "indirect_write_rows_after_first_expansion": len(
            [r for r in post_first if str(r.get("tool_name")) in INDIRECT_WRITE_TOOLS and r.get("ok") is True]),
    }

    flags = []
    if blob_report["problems"]:
        flags.append(f"BLOB_PROBLEMS:{len(blob_report['problems'])}")
    for c in claims_out:
        if str(c.get("verdict", "")).startswith("FLAG"):
            flags.append(f"{c['verdict']}:{c.get('id') or c.get('sha256')[:12]}")
    if la or lm or ld:
        flags.append(f"LIVE_DRIFT_VS_HEAD:added={len(la)},modified={len(lm)},deleted={len(ld)}")
    if len(unlogged["unlogged"]) > 0:
        flags.append(f"UNLOGGED_FILES:{len(unlogged['unlogged'])}")

    return {
        "ok": True,
        "tool": "forged_checkpoint_hash_cosign",
        "workspace": str(ws),
        "store": str(store),
        "checkpoints": cps,
        "anchor": anchor,
        "baseline": baseline,
        "lockdown": lockdown,
        "head": head,
        "pre_expansion_checkpoints": pre_exp,
        "first_expansion_action": first_action,
        "blob_verification": blob_report,
        "chain_links": chain,
        "manifest_diffs": diffs,
        "claim_verification": claims_out,
        "watch_files": watch_out,
        "live_vs_head_drift": {"added": la, "modified": lm, "deleted": ld,
                               "live_files": len(live_files)},
        "unlogged_work": unlogged,
        "write_census": census,
        "flags": flags,
        "verdict": ("COSIGN_CLEAN" if not flags else
                    ("COSIGN_CLEAN_WITH_FLAGS" if not blob_report["problems"] else "COSIGN_REJECT")),
    }
