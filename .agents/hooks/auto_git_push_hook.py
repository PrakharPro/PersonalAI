from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

_EDIT_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_MAX_TRACKED_CONVERSATIONS = 50


def _normalize_rel_path(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1]
    return cleaned.replace("\\", "/")


def _is_ignored_untracked(path: str) -> bool:
    norm = _normalize_rel_path(path).lstrip("./")
    return norm == "data" or norm.startswith("data/")


def _parse_git_status(porcelain: str) -> tuple[list[str], list[str]]:
    """Split git status --porcelain into (tracked_dirty_paths, relevant_untracked_paths)."""
    tracked_dirty: list[str] = []
    untracked_code: list[str] = []
    for raw_line in (porcelain or "").splitlines():
        line = raw_line.rstrip("\r\n")
        if len(line) < 4:
            continue
        code = line[:2]
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        rel = _normalize_rel_path(path_part)
        if not rel:
            continue
        if code == "??":
            if not _is_ignored_untracked(rel):
                untracked_code.append(rel)
        else:
            tracked_dirty.append(rel)
    return sorted(set(tracked_dirty)), sorted(set(untracked_code))


def _git(cwd: Path, args: list[str], *, timeout_s: float = 5.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, (proc.stdout or "")
    except Exception:
        return 1, ""


def _inspect_repo(cwd: Path) -> dict[str, Any] | None:
    rc_root, out_root = _git(cwd, ["rev-parse", "--show-toplevel"])
    root_str = out_root.strip()
    if rc_root != 0 or not root_str:
        return None
    root = Path(root_str)

    rc_branch, out_branch = _git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = out_branch.strip() if rc_branch == 0 else ""

    rc_head, out_head = _git(root, ["rev-parse", "HEAD"])
    head = out_head.strip() if rc_head == 0 else ""

    rc_status, out_status = _git(root, ["status", "--porcelain"])
    tracked_dirty, untracked_code = _parse_git_status(out_status) if rc_status == 0 else ([], [])

    ahead_count = 0
    rc_origin, _ = _git(root, ["rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"])
    if rc_origin == 0:
        rc_ahead, out_ahead = _git(root, ["rev-list", "--count", "origin/main..HEAD"])
        if rc_ahead == 0:
            try:
                ahead_count = max(0, int(out_ahead.strip() or "0"))
            except ValueError:
                ahead_count = 0

    root_norm = root_str.replace("\\", "/").lower()
    is_isolated_worktree = (
        ".rsi_worktrees" in root_norm
        or "project_worktrees" in root_norm
        or branch.startswith("rsi/")
        or branch.startswith("kiri/")
    )
    return {
        "root": root_str,
        "branch": branch,
        "is_rsi_worktree": is_isolated_worktree,
        "head": head,
        "tracked_dirty": tracked_dirty,
        "untracked_code": untracked_code,
        "ahead_count": ahead_count,
    }


def _state_file(payload: dict[str, Any]) -> Path:
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        return Path(art_dir) / "scratch" / ".auto_git_push_hook_state.json"
    return Path(tempfile.gettempdir()) / "agy_auto_git_push_state.json"


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep bounded to the most recent conversations.
        keys = list(data.keys())
        if len(keys) > _MAX_TRACKED_CONVERSATIONS:
            for stale_key in keys[: len(keys) - _MAX_TRACKED_CONVERSATIONS]:
                data.pop(stale_key, None)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _resolve_cwd(payload: dict[str, Any]) -> Path:
    raw_cwd = str(payload.get("cwd") or "").strip()
    if raw_cwd:
        p = Path(raw_cwd)
        if p.exists():
            return p
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths:
        first = Path(str(ws_paths[0]))
        if first.exists():
            return first
    return Path(__file__).resolve().parents[2]


def handle_hook_event(payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hookEventName") or "").strip()
    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    cwd = _resolve_cwd(payload)
    state_path = _state_file(payload)

    if event == "PreInvocation":
        inv_num = int(payload.get("invocationNum", 0) or 0)
        if inv_num == 0:
            info = _inspect_repo(cwd)
            if info is not None:
                state = _load_state(state_path)
                state[conv_id] = {
                    "head": info["head"],
                    "dirty_set": sorted(set(info["tracked_dirty"] + info["untracked_code"])),
                    "edited_this_turn": False,
                }
                _save_state(state_path, state)
        return {}

    if event == "PostToolUse":
        err = str(payload.get("error") or "").strip()
        tool_call = payload.get("toolCall")
        tool_name = (
            str(tool_call.get("name") or "").strip().lower()
            if isinstance(tool_call, dict)
            else ""
        )
        if not err and tool_name in _EDIT_TOOLS:
            state = _load_state(state_path)
            entry = state.get(conv_id)
            if not isinstance(entry, dict):
                entry = {"head": "", "dirty_set": [], "edited_this_turn": True}
            else:
                entry["edited_this_turn"] = True
            state[conv_id] = entry
            _save_state(state_path, state)
        return {}

    if event == "Stop":
        term_reason = str(payload.get("terminationReason") or "").strip()
        fully_idle = bool(payload.get("fullyIdle", True))
        continuation_active = bool(payload.get("continuationActive", False))
        if term_reason != "NO_TOOL_CALL" or not fully_idle or continuation_active:
            return {"decision": "allow"}

        info = _inspect_repo(cwd)
        if info is None or info["is_rsi_worktree"] or info["branch"] != "main":
            return {"decision": "allow"}

        state = _load_state(state_path)
        snap = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}
        prev_dirty = set(snap.get("dirty_set") or [])
        prev_head = str(snap.get("head") or "")
        edited_this_turn = bool(snap.get("edited_this_turn", False))

        current_dirty = sorted(set(info["tracked_dirty"] + info["untracked_code"]))
        new_dirty = sorted(set(current_dirty) - prev_dirty)
        head_changed = bool(prev_head) and info["head"] != prev_head

        turn_made_changes = edited_this_turn or bool(new_dirty) or head_changed
        if not turn_made_changes:
            return {"decision": "allow"}

        pending_files = new_dirty if new_dirty else (current_dirty if edited_this_turn else [])
        ahead = int(info["ahead_count"])
        if not pending_files and ahead <= 0:
            return {"decision": "allow"}

        parts: list[str] = []
        if pending_files:
            preview = ", ".join(pending_files[:8])
            if len(pending_files) > 8:
                preview += f" (+{len(pending_files) - 8} more)"
            parts.append(f"uncommitted file(s): {preview}")
        if ahead > 0:
            parts.append(f"{ahead} unpushed commit(s) ahead of origin/main")

        summary = "; ".join(parts)
        reason = (
            f"Workspace rule (AGENTS.md): this turn left {summary} on `main`. "
            "Stage and commit only your verified task changes (excluding `.env`, secrets, "
            "runtime `data/` files, and unrelated edits), then run `git push origin main` "
            "before concluding. If tests are failing or the user explicitly asked not to "
            "commit/push, explain why and conclude."
        )
        return {"decision": "continue", "reason": reason}

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = handle_hook_event(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
