TOOL_SPEC = {'name': 'forged_hang_collateral_probe', 'slug': 'hang_collateral_probe', 'description': 'READ-ONLY forensic probe for collateral damage from timed-out shell commands: scans roots for artifacts modified inside a UTC window, zero-byte files, temp/partial/lock leftovers (.tmp .part .swp .lock ~), and JSON files that no longer parse. Never writes, never deletes.', 'parameters': {'type': 'object', 'properties': {'roots': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Directories to scan (absolute or ~-relative). Missing roots are reported, not created.'}, 'since_utc': {'type': 'string', 'description': 'ISO8601 UTC window start, e.g. 2026-12-20T18:00:00Z'}, 'until_utc': {'type': 'string', 'description': 'ISO8601 UTC window end'}, 'max_depth': {'type': 'integer', 'description': 'Directory recursion cap (default 8)'}, 'max_files': {'type': 'integer', 'description': 'Hard file cap (default 40000)'}, 'include_cache_dirs': {'type': 'boolean', 'description': 'Include .venv/__pycache__/.pytest_cache/node_modules (default false)'}}, 'required': ['roots'], 'additionalProperties': False}, 'tier': 'READ_ONLY'}

"""Read-only collateral-damage probe for shell commands killed by timeout.

Stat-only walk. No writes, no deletes, no chmod. Reports:
  - window_hits           files whose mtime falls inside [since_utc, until_utc]
  - zero_byte             zero-length files (truncated-write candidate)
  - temp_leftovers        .tmp/.temp/.part/.partial/.new/.swp/.swo/.bak/.orig/.lck/.lock/~ suffixes
  - lock_files            *.lock / *.lck (e.g. .git/index.lock from a killed git)
  - unparsable_in_window  .json files touched in the window that no longer parse
"""
import datetime
import json
import os

TEMP_SUFFIXES = (".tmp", ".temp", ".part", ".partial", ".new", ".swp", ".swo",
                 ".bak", ".orig", ".lck", ".lock", "~")
SKIP_DIRS = {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".idea", ".vscode", ".git"}


def _ts(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    txt = str(s).strip().replace("Z", "+00:00")
    return datetime.datetime.fromisoformat(txt).timestamp()


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(args, ctx):
    args = args or {}
    since = _ts(args.get("since_utc"))
    until = _ts(args.get("until_utc"))
    max_depth = int(args.get("max_depth") or 8)
    max_files = int(args.get("max_files") or 40000)
    include_skipped = bool(args.get("include_cache_dirs"))

    out = {
        "roots": [],
        "exists": {},
        "window": [_iso(since) if since is not None else None,
                   _iso(until) if until is not None else None],
        "scanned_files": 0,
        "truncated_scan": False,
        "window_hits": [],
        "zero_byte": [],
        "temp_leftovers": [],
        "lock_files": [],
        "unparsable_in_window": [],
        "errors": [],
    }

    for raw_root in (args.get("roots") or []):
        root = os.path.abspath(os.path.expanduser(str(raw_root)))
        exists = os.path.isdir(root)
        out["exists"][root] = exists
        if not exists:
            out["errors"].append("missing root: %s" % root)
            continue
        out["roots"].append(root)
        base_depth = root.rstrip("\\/").count(os.sep)

        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.rstrip("\\/").count(os.sep) - base_depth
            dirnames[:] = sorted(
                d for d in dirnames
                if include_skipped or d not in SKIP_DIRS
            )
            if depth >= max_depth:
                dirnames[:] = []
            for fn in filenames:
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp)
                except OSError as exc:
                    out["errors"].append("stat %s: %s" % (fp, exc))
                    continue
                out["scanned_files"] += 1
                if out["scanned_files"] > max_files:
                    out["truncated_scan"] = True
                    break
                low = fn.lower()
                rec = {
                    "path": fp,
                    "rel": os.path.relpath(fp, root),
                    "size": st.st_size,
                    "mtime": _iso(st.st_mtime),
                }
                if st.st_size == 0:
                    out["zero_byte"].append(rec)
                if low.endswith(TEMP_SUFFIXES):
                    out["temp_leftovers"].append(rec)
                if low.endswith(".lock") or low.endswith(".lck"):
                    out["lock_files"].append(rec)
                in_window = ((since is None or st.st_mtime >= since)
                             and (until is None or st.st_mtime <= until))
                if in_window:
                    out["window_hits"].append(rec)
                    if low.endswith(".json") and st.st_size > 0:
                        try:
                            with open(fp, "r", encoding="utf-8") as fh:
                                json.load(fh)
                        except Exception as exc:
                            out["unparsable_in_window"].append(
                                dict(rec, error=str(exc)[:200]))
            if out["truncated_scan"]:
                break

    out["counts"] = {k: len(out[k]) for k in (
        "window_hits", "zero_byte", "temp_leftovers", "lock_files",
        "unparsable_in_window")}
    clean = (out["counts"]["temp_leftovers"] == 0
             and out["counts"]["lock_files"] == 0
             and out["counts"]["unparsable_in_window"] == 0
             and out["counts"]["window_hits"] == 0)
    out["verdict"] = "no_impact_observed" if clean else "review_required"
    return out
