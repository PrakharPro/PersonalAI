"""READ-ONLY countersign witness for Shade delivery receipts (v4).

Answers, from disk only, and writes nothing:
  * is blackboard item <receipt_id> persisted in data/celestia_blackboard.json (index/ts/author),
  * sha256 of title/body + one canonical countersign digest over id|ts|author|title|body,
  * WHERE each checkpoint id named in the receipt is witnessed (durable index vs -wal pages),
  * whether the persisted 24h timer for the accord is visible in the MAIN sqlite db pages or only
    in an un-checkpointed -wal file (byte census: main file vs -wal file),
  * what the CONCLAVE LEDGER itself records for the meeting (latest revision, rsvps verbatim,
    snub, bond deltas, interventions, accord state) + how the engine appends revisions (code probe,
    so a hand-append is never attempted blind).
"""
from __future__ import annotations

TOOL_SPEC = {'name': 'forged_receipt_countersign_witness', 'slug': 'receipt_countersign_witness', 'description': "READ-ONLY countersign witness: proves a blackboard receipt is on disk, stamps sha256 + canonical countersign digest, locates every checkpoint anchor named in it (durable index vs -wal only), probes whether the 24h timer exists in main-db pages or only un-checkpointed -wal, and pulls the conclave ledger's own RSVP-snub record with a read-only code probe of how the engine appends revisions. Writes nothing.", 'parameters': {'additionalProperties': False, 'properties': {'meeting_id': {'description': 'Conclave meeting id whose ledger record to pull (default mtg_9a545c34).', 'type': 'string'}, 'receipt_id': {'description': 'Blackboard item id of the delivery receipt to witness (default bb_dadc2c00).', 'type': 'string'}, 'workspace': {'description': 'Workspace root (default C:\\Users\\hp\\Downloads\\Personal AI).', 'type': 'string'}}, 'required': [], 'type': 'object'}, 'tier': 'READ_ONLY'}


import datetime as _dt
import hashlib
import json
import os
from typing import Any

DEFAULT_WS = r"C:\Users\hp\Downloads\Personal AI"
MAX_SCAN_BYTES = 16 * 1024 * 1024
BIN_DBS = ("memory.db", "missions.db", "experience_graph.db", "telemetry.db")


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return _dt.datetime.fromtimestamp(float(ts), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def _walk(root: str, max_depth: int = 3) -> list[str]:
    out: list[str] = []
    if not os.path.isdir(root):
        return out
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in ("blobs", "__pycache__")]
        for fn in filenames:
            out.append(os.path.join(dirpath, fn))
    return out


def _census(paths: list[str], data: str, needles: dict[str, str]) -> dict[str, Any]:
    found: dict[str, list[str]] = {k: [] for k in needles}
    scanned = 0
    parent = os.path.dirname(data)
    for p in paths:
        try:
            if os.path.getsize(p) > MAX_SCAN_BYTES:
                continue
            with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                raw = fh.read()
        except Exception:
            continue
        scanned += 1
        rel = os.path.relpath(p, parent)
        for key, needle in needles.items():
            if needle and needle in raw:
                found[key].append(rel)
    return {"scanned_files": scanned, "found": found}


def _durability(rel_paths: list[str]) -> dict[str, Any]:
    wal = [p for p in rel_paths if p.endswith("-wal") or p.endswith("-shm")]
    durable = [p for p in rel_paths if p not in wal]
    return {"durable_witnesses": durable, "wal_only_witnesses": wal,
            "durable": bool(durable), "wal_only": bool(wal) and not durable}


def _wal_probe(data: str, needle: str) -> list[dict[str, Any]]:
    """Byte census: is `needle` present in the MAIN db file, or only in its -wal?"""
    nb = needle.encode("utf-8")
    out: list[dict[str, Any]] = []
    for name in BIN_DBS:
        main = os.path.join(data, name)
        wal = main + "-wal"
        row: dict[str, Any] = {"db": name, "main_exists": os.path.isfile(main),
                               "main_bytes": os.path.getsize(main) if os.path.isfile(main) else 0,
                               "wal_exists": os.path.isfile(wal),
                               "wal_bytes": os.path.getsize(wal) if os.path.isfile(wal) else 0,
                               "needle_in_main": 0, "needle_in_wal": 0}
        for path, key in ((main, "needle_in_main"), (wal, "needle_in_wal")):
            try:
                with open(path, "rb") as fh:
                    row[key] = fh.read().count(nb)
            except Exception:
                row[key] = -1
        row["wal_only"] = row["needle_in_wal"] > 0 and row["needle_in_main"] == 0
        out.append(row)
    return out


def _code_probe(ws: str) -> dict[str, Any]:
    """How does the engine persist/appends meeting revisions? Read-only, excerpt only."""
    out: dict[str, Any] = {}
    for rel, keys in (("core/shade_conclave.py", ("shade_conclaves.jsonl", "def _append_revision",
                                                  "def query_meetings", "revision")),
                      ("shade_conclave.py", ("shade_conclaves.jsonl", "def _append_revision"))):
        p = os.path.join(ws, rel)
        if not os.path.isfile(p):
            out[rel] = {"exists": False}
            continue
        lines = open(p, "r", encoding="utf-8", errors="ignore").read().splitlines()
        hits = []
        for i, ln in enumerate(lines, start=1):
            s = ln.strip()
            if s.startswith("def _append_revision") or "shade_conclaves.jsonl" in s or "def query_meetings" in s:
                hits.append({"line": i, "text": s[:200]})
            if len(hits) >= 12:
                break
        out[rel] = {"exists": True, "lines": len(lines), "hits": hits}
    return out


def _load_board(path: str) -> tuple[list[dict], dict[str, Any]]:
    meta: dict[str, Any] = {"path": path, "exists": os.path.isfile(path)}
    if not meta["exists"]:
        return [], meta
    meta["size"] = os.path.getsize(path)
    meta["mtime_utc"] = _iso(os.path.getmtime(path))
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        items = []
    return [i for i in items if isinstance(i, dict)], meta


def _find_board_item(items: list[dict], item_id: str) -> dict[str, Any] | None:
    for idx, it in enumerate(items):
        if it.get("id") == item_id:
            return {"index_in_file": idx, "total_items_in_file": len(items),
                    **{k: it.get(k) for k in ("id", "ts", "kind", "author_id", "priority", "status", "target_shade_id")},
                    "title_sha256": _sha(str(it.get("title") or "")),
                    "body_sha256": _sha(str(it.get("body") or "")),
                    "body_bytes": len(str(it.get("body") or "").encode("utf-8"))}
    return None


def _ledger_record(path: str, meeting_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {"path": path, "exists": os.path.isfile(path), "revisions": 0}
    if not out["exists"]:
        return out
    recs: list[dict] = []
    with open(path, "r", encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln or meeting_id not in ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("id") == meeting_id:
                recs.append(r)
    out["revisions"] = len(recs)
    if not recs:
        return out
    recs.sort(key=lambda r: int(r.get("revision") or 0))
    last = recs[-1]
    accord = last.get("accord") or {}
    rsvps = last.get("rsvps") or {}
    bonds = [b for b in (last.get("bond_deltas") or [])
             if isinstance(b, dict) and ("space" in (b.get("from_id"), b.get("to_id")))]
    out.update({
        "latest_revision": last.get("revision"),
        "ts_start": last.get("ts_start"),
        "ts_end": last.get("ts_end"),
        "mode": last.get("mode"),
        "caller_id": last.get("caller_id"),
        "attendees": last.get("attendees"),
        "rsvps": {k: {"decision": v.get("decision"), "score": v.get("score"),
                      "reply": v.get("reply"), "ts": v.get("ts")}
                  for k, v in rsvps.items() if isinstance(v, dict)},
        "snub": ({k: {"decision": (rsvps.get(k) or {}).get("decision"),
                      "score": (rsvps.get(k) or {}).get("score"),
                      "reply_verbatim": (rsvps.get(k) or {}).get("reply"),
                      "ts": (rsvps.get(k) or {}).get("ts"),
                      "reply_sha256": _sha(str((rsvps.get(k) or {}).get("reply") or ""))}
                  for k in rsvps if (rsvps.get(k) or {}).get("decision") == "rejected"} or None),
        "bond_deltas_touching_space": bonds,
        "interventions": last.get("interventions") or [],
        "accord": {"id": accord.get("id"), "approval_status": accord.get("approval_status"),
                   "approved_by": accord.get("approved_by"),
                   "approval_rationale": accord.get("approval_rationale"),
                   "approved_ts": accord.get("approved_ts"),
                   "execution_result": accord.get("execution_result")},
        "record_sha256": _sha(json.dumps(last, sort_keys=True, default=str)),
    })
    return out


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    args = args or {}
    ws = args.get("workspace") or DEFAULT_WS
    receipt_id = args.get("receipt_id") or "bb_dadc2c00"
    meeting_id = args.get("meeting_id") or "mtg_9a545c34"
    data = os.path.join(ws, "data")

    items, board_meta = _load_board(os.path.join(data, "celestia_blackboard.json"))
    item = _find_board_item(items, receipt_id)

    anchor_ids: list[str] = []
    if item:
        full = next((i for i in items if i.get("id") == receipt_id), {})
        for tok in str(full.get("body") or "").replace("\n", " ").split():
            tok = tok.strip(".,;:()[]")
            if tok.startswith("cp_") and tok not in anchor_ids:
                anchor_ids.append(tok)

    files = _walk(data, max_depth=3)
    needles = {a: a for a in anchor_ids}
    needles["__meeting__"] = meeting_id
    cens = _census(files, data, needles)
    found = cens["found"]

    anchors = []
    for a in anchor_ids:
        wf = [f for f in found.get(a, []) if not f.endswith("celestia_blackboard.json")]
        anchors.append({"id": a, "witness_files": wf, "witnessed_on_disk": bool(wf),
                        "durability": _durability(wf)})

    ledger = _ledger_record(os.path.join(data, "shade_conclaves.jsonl"), meeting_id)
    wal = _wal_probe(data, meeting_id)
    code = _code_probe(ws)

    digest_payload = json.dumps({
        "receipt": None if not item else {k: item[k] for k in ("id", "ts", "author_id", "title_sha256", "body_sha256")},
        "ledger": {"latest_revision": ledger.get("latest_revision"), "record_sha256": ledger.get("record_sha256")},
    }, sort_keys=True)

    flags = []
    if not board_meta.get("exists"):
        flags.append("BOARD_FILE_MISSING")
    elif item is None:
        flags.append("RECEIPT_NOT_ON_DISK")
    else:
        flags.append("RECEIPT_ON_DISK")
    unwitnessed = [a["id"] for a in anchors if not a["witnessed_on_disk"]]
    wal_only = [a["id"] for a in anchors if a["durability"]["wal_only"]]
    if unwitnessed:
        flags.append("ANCHORS_UNWITNESSED:" + ",".join(unwitnessed))
    if wal_only:
        flags.append("ANCHORS_WAL_ONLY:" + ",".join(wal_only))
    if anchors and not unwitnessed and not wal_only:
        flags.append("ALL_ANCHORS_DURABLE")
    if ledger.get("snub"):
        flags.append("SNUB_IN_CONCLAVE_LEDGER")
    for row in wal:
        if row["wal_only"]:
            flags.append("TIMER_WAL_ONLY:" + row["db"])
        elif row["needle_in_main"] > 0:
            flags.append("TIMER_IN_MAIN_DB:" + row["db"])

    return {
        "ok": True,
        "tool": "receipt_countersign_witness",
        "version": 4,
        "generated_at": _iso(_dt.datetime.now(_dt.timezone.utc).timestamp()),
        "workspace": ws,
        "board_file": board_meta,
        "receipt": item,
        "anchors_named_in_receipt": anchors,
        "conclave_ledger": ledger,
        "timer_wal_probe": wal,
        "ledger_engine_code_probe": code,
        "data_files_scanned": cens["scanned_files"],
        "countersign_digest": _sha(digest_payload),
        "countersign_digest_input": digest_payload,
        "flags": flags,
    }
