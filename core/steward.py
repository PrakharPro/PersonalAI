from __future__ import annotations

import ast
import asyncio
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import difflib
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import py_compile
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority
from core.synapses import win32_window_steward_synapse
from core.synapses.steward_miniapps_synapse import StewardMiniAppsSynapse
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools import skill_evolution
from core.cognition import dev_wingman
from core.tools.workspace import hidden_window_creationflags
from plugins.senses.dev_log_tailer import DevLogTracebackTailerSense

logger = logging.getLogger("desktop_friend.steward")

STEWARD_LIGHTNING_MODEL: Final[str] = "nvidia/nemotron-3.5-lightning-30b-a3b"
STEWARD_DEEP_MODEL: Final[str] = "nvidia/nemotron-3.5-super-vl-120b-a12b"

SENSITIVE_PRIVACY_MARKERS: Final[tuple[str, ...]] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "protonpass",
    ".env",
    "password",
    "credential",
    "secret",
    "inprivate",
    "incognito",
    "bank",
    "checkout",
    "stripe",
    "paypal",
    "login",
    "signin",
    "oauth",
    "2fa",
    "authenticator",
)

PROTECTED_PROCESS_NAMES: Final[frozenset[str]] = frozenset(
    {
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "lsass.exe",
        "svchost.exe",
        "system",
        "registry",
        "smss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "code.exe",
        "antigravity.exe",
        "windowsterminal.exe",
        "wt.exe",
        "powershell.exe",
        "pwsh.exe",
    }
)

ORPHAN_ALLOWLIST_MARKERS: Final[tuple[str, ...]] = (
    "pytest",
    "playwright",
    "--headless",
    "chromedriver",
    "msedgedriver",
    "vitest",
    "jest",
)

TEMP_CLUTTER_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".tmp",
        ".crdownload",
        ".part",
        ".err",
        ".dmp",
    }
)

INDEXABLE_DOC_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".pdf",
        ".md",
        ".txt",
        ".py",
        ".json",
        ".csv",
        ".docx",
    }
)

DEV_MEDIC_PORTS: Final[tuple[int, ...]] = (3000, 5173, 5174, 8000, 8080)

_DOWNLOAD_TRIAGE_RULES: Final[tuple[tuple[str, frozenset[str]], ...]] = (
    ("Installers", frozenset({".exe", ".msi", ".msix", ".bat"})),
    ("Archives", frozenset({".zip", ".7z", ".rar", ".tar", ".gz"})),
    ("Documents", frozenset({".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".csv"})),
    ("Media", frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".mkv", ".mp3", ".wav"})),
)

_DUP_COPY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<base>.+?)(?:\s*\(\d+\)|\s*-\s*Copy)(?P<ext>\.[^.\\/]+)?$",
    re.IGNORECASE,
)

MAX_PROPOSALS: Final[int] = 60
MAX_LEDGER_ITEMS: Final[int] = 120
MAX_INDEXABLE_BYTES: Final[int] = 15 * 1024 * 1024
DEFAULT_THRESHOLD: Final[float] = 0.55
MIN_THRESHOLD: Final[float] = 0.20
MAX_THRESHOLD: Final[float] = 0.95
MIN_REGIME_DEBOUNCE_S: Final[float] = 12.0

RONOVA_SHADE_IDENTITY: Final[dict[str, str]] = {
    "shade_id": "death", "name": "Ronova", "title": "Shade of Death",
    "archetype": "Institutional Enforcer", "accent": "#f43f5e",
    "sigil_id": "eclipse_eye", "motto": "What breaks under my probe had no right to ship.",
}
_RONOVA_DRAMA_ALIASES: Final[dict[str, str]] = {
    "surgical": "surgical", "low": "surgical", "imperious": "imperious",
    "medium": "imperious", "final_verdict": "final_verdict", "high": "final_verdict",
}
RONOVA_DRAMA_MODIFIERS: Final[dict[str, dict[str, Any]]] = {
    "surgical": {"intensity": 0.45, "cadence": "razor_verdict", "seal": "Ronova • Eclipse Audit", "machiavellian_maxim": "Dead weight spared today becomes tomorrow's leverage for failure."},
    "imperious": {"intensity": 0.75, "cadence": "docket_pressure", "seal": "Ronova • Death Verdict", "machiavellian_maxim": "Mercy to decay is sabotage against the host; I cut early so nothing else claims the knife."},
    "final_verdict": {"intensity": 1.0, "cadence": "constitutional_line", "seal": "Ronova • Final Quietus", "machiavellian_maxim": "What cannot justify its pulse under my probe forfeits its seat on this machine."},
}


def _rt(tag: str, v1: str, v2: str, reasoning: str, reprieve: str) -> dict[str, Any]:
    return {"title_tag": tag, "verdicts": (v1, v2), "machiavellian_reasoning": reasoning, "undo_reprieve": reprieve}


RONOVA_ACTION_TEMPLATES: Final[dict[str, dict[str, Any]]] = {
    "quarantine_files": _rt("Ronova Cull", "Sealed condemned clutter inside the Eclipse Vault.", "Removed decayed artifacts into reversible burial.", "Leaving dead debris alive invites confusion and weakens control; only the Eclipse Vault holds it hostage pending Undo.", "Ronova grants a stay of execution: {count} file(s) exhumed from the Eclipse Vault. Remember what you chose to spare."),
    "quarantine_clutter": _rt("Ronova Verdict", "Stale debris and duplicate parasites stand condemned for the Eclipse Vault.", "Docket calls for swift burial of expired clutter before it rots the workspace.", "Unclaimed temp husks consume attention and mask real defects; silence them now with a reversible stay.", "Ronova rescinds burial for {count} condemned file(s) and returns them to disk."),
    "triage_downloads": _rt("Ronova Order", "Sorted neglected files into disciplined crypts by kind.", "Imposed hierarchy on feral downloads before disorder claimed leverage.", "Chaos favors friction and hides urgent artifacts; compartmentalizing assets restores sovereign command.", "Ronova dismantles the crypt sorting: {count} file(s) returned to their disorderly origins."),
    "downloads_indexed": _rt("Ronova Ledger", "Cataloged fresh arrivals under the Eclipse Eye.", "Recorded incoming documents into the permanent ledger before they vanish.", "Unindexed knowledge is already half-dead; cataloging secures recall leverage before the trail cools.", "Ronova closes the ledger entry without resurrecting erased lines."),
    "dirty_repo_checkpoint": _rt("Ronova Shroud", "Bound uncommitted work in a crash-proof shroud.", "Preserved exposed changes before an abrupt fault could harvest them.", "Unbacked momentum hands ruin to chance; a silent shroud keeps git HEAD untouched while denying loss its prize.", "Shroud remains sealed in the checkpoint archive."),
    "apply_shadow_patch": _rt("Ronova Judgment", "Executed a pytest-verified sentence; only code that survived the probe enters the live tree.", "Severed the defect inside shadow isolation and enthroned the verified survivor.", "Unverified hypotheses deserve oblivion, not production; pre-patch bytes wait in custody for 1-click Undo.", "Ronova reverses the sentence on {target}: pre-patch bytes restored; the original flaw walks free."),
    "reap_orphan": _rt("Ronova Quietus", "Executed a dead-parent headless orphan lingering past its rightful term.", "Terminated an ownerless worker bleeding memory from the shadows.", "Processes that outlive their master answer to nobody and starve live work; quietus is the only honest audit.", "Quietus on terminated processes cannot be undone; only clean restarts earn a second pulse."),
    "reap_process": _rt("Ronova Sentence", "Condemned a resource squatter draining host capacity.", "Issued an execution warrant against a process starving live control.", "Every stuck port or bloated daemon taxes sovereign execution; remove the parasite or surrender headroom.", "Process termination is irreversible; confirm guilt before lowering the blade."),
    "auto_workspace_sync": _rt("Ronova Jurisdiction", "Shifted command jurisdiction to match live focus.", "Realigned active territory before split attention dulled execution.", "Operating in the wrong repository burns turns and invites careless edits; seize the true ground immediately.", "Jurisdiction restored to prior workspace."),
    "workspace_sync": _rt("Ronova Jurisdiction", "Proposed jurisdiction shift to match sustained focus.", "Consolidated command over the workspace already holding attention.", "A divided context yields weak decisions; crown the active repository so every probe hits the right target.", "Jurisdiction shift rescinded."),
    "visual_diagnosis": _rt("Ronova Probe", "Pierced the debug spiral under the Eclipse Eye to expose the defect.", "Autopsied the live frame in RAM and isolated the bleeding fault.", "Blind retries bleed time and morale; cold scrutiny ends the spiral in one cut.", "Visual verdict leaves no disk scar to exhume."),
    "som_desktop_rescue": _rt("Ronova Strike", "Pinned the offending dialog control via grounded Set-of-Mark targeting.", "Issued a 1-click Ring-1 strike against the verified UI control.", "Unverified clicks invite chaos; only safety-screened UIA coordinates earn the blade.", "Ronova notes the rescue click on {target} was dispatched under Ring-1 approval."),
    "ghost_shift_brief": _rt("Ronova Post-Mortem", "Filed the return autopsy of what died, passed, and survived in your absence.", "Prepared the shadow-shift ledger so you re-enter with total leverage.", "Returning blind forfeits the first move; a ruthless post-mortem puts the decisive next strike in hand.", "Post-mortem dossier acknowledged."),
    "skill_crystallization": _rt("Ronova Doctrine", "Etched a recurring ritual into permanent doctrine so manual toil dies.", "Codified repeated execution into a blade callable on command.", "Repeating manual steps by hand concedes leverage to entropy; automate the ritual once and bury the chore.", "Doctrine proposal withdrawn."),
    "automation_suggestion": _rt("Ronova Sentinel", "Deputized an automated enforcer to execute recurring failure on sight.", "Assigned standing watch so repeated friction meets immediate response.", "Recurring faults survive only where vigilance sleeps; bind a trigger and starve them of surprise.", "Standing sentinel order rescinded."),
    "prune_memories": _rt("Ronova Quietus", "Consigned stale low-salience memories to soft quietus in the Eclipse Archive.", "Culled aged, low-weight recollections clogging active recall.", "An archive bloated with dead trivia blinds its sovereign; purge minor ghosts while keeping resurrection one click away.", "Ronova rescinds quietus: {count} memory record(s) exhumed into active recall. May their revival justify the clutter."),
    "open_file": _rt("Ronova Summons", "Unsealed the requested file into active focus.", "Opened the target artifact directly on the desktop.", "Delay between intent and visibility bleeds momentum; put the artifact straight in hand with clean undo tracking.", "Ronova closes focus tracking for {target} and restores prior desktop focus state."),
    "launch_app": _rt("Ronova Invocation", "Launched an approved Windows utility for immediate work.", "Invoked the requested desktop tool under clean PID custody.", "Unmonitored spawns linger as noise; every launch carries a PID record for one-click reversal.", "Ronova revokes invocation: terminated {target}."),
    "write_note": _rt("Ronova Inscription", "Inscribed the requested note atomically inside the workspace.", "Committed workspace text with pre-write bytes sealed for Undo.", "Unbacked edits forfeit reversibility; exact prior bytes sit in custody for one-click rollback.", "Ronova erases the inscription on {target} and restores prior file bytes."),
    "toggle_setting": _rt("Ronova Decree", "Flipped the requested operational toggle immediately.", "Updated runtime configuration under snapshot custody.", "Silent state drift breeds confusion; every toggle records its prior boolean for instant reversal.", "Ronova restores {target} to its previous setting state."),
    "default": _rt("Ronova Edict", "Executed under the Eclipse Eye with sparse institutional finality.", "Enforced stewardship order to protect host leverage.", "Unexamined drift compounds quietly until it dictates terms; intervene cleanly and record every cut.", "Ronova rescinds edict: {count} item(s) restored from custody."),
}

SAFE_LAUNCH_APPS: Final[frozenset[str]] = frozenset(
    {
        "notepad", "notepad.exe",
        "calc", "calc.exe",
        "explorer", "explorer.exe",
        "mspaint", "mspaint.exe",
        "code", "code.exe",
        "wt", "wt.exe",
        "snippingtool", "snippingtool.exe",
        "taskmgr", "taskmgr.exe",
        "obsidian", "obsidian.exe",
    }
)
BLOCKED_LAUNCH_APPS: Final[frozenset[str]] = frozenset(
    {
        "cmd", "cmd.exe",
        "powershell", "powershell.exe",
        "pwsh", "pwsh.exe",
        "regedit", "regedit.exe",
        "diskpart", "diskpart.exe",
        "format", "format.com",
        "shutdown", "shutdown.exe",
        "wscript", "wscript.exe",
        "cscript", "cscript.exe",
        "mshta", "mshta.exe",
    }
)
IMMUTABLE_STEWARD_WRITE_NAMES: Final[frozenset[str]] = frozenset({"launcher.py", "catastrophic_fuse.py"})
TOGGLEABLE_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "enabled",
        "auto_quarantine_temp",
        "auto_reap_orphans",
        "auto_sync_workspace",
        "auto_triage_downloads",
        "dev_port_medic_enabled",
        "ghost_shift_enabled",
        "auto_apply_verified_patches",
        "speculative_solver_enabled",
        "visual_struggle_enabled",
        "proactive_os_enabled",
        "auto_sync_proactive_workspace",
        "ronova_flavor_enabled",
        "auto_prune_memories",
    }
)
TOGGLEABLE_STATE_KEYS: Final[frozenset[str]] = frozenset({"dnd_mode", "privacy_mode", "overlay_compact"})
UNDOABLE_STEWARD_KINDS: Final[frozenset[str]] = frozenset(
    {
        "open_file",
        "launch_app",
        "write_note",
        "write_file",
        "toggle_setting",
        "workspace_sync",
        "quarantine_clutter",
        "triage_downloads",
        "apply_shadow_patch",
        "prune_memories",
    }
)
OS_ACTION_CATEGORIES: Final[dict[str, str]] = {
    "open_file": "file",
    "launch_app": "app",
    "write_note": "note",
    "write_file": "note",
    "toggle_setting": "setting",
    "workspace_sync": "workspace",
    "quarantine_clutter": "cleanup",
    "triage_downloads": "cleanup",
    "apply_shadow_patch": "patch",
    "prune_memories": "memory",
}


def default_file_opener(path: Path) -> tuple[bool, str]:
    """Open an existing local file with the OS default handler."""
    if not path.exists():
        return False, f"file_not_found:{path}"
    if sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True, f"opened:{path.name}"
        except OSError as exc:
            return False, str(exc)[:180]
    return True, f"opened:{path.name}"


def default_app_launcher(app_name: str, args: Sequence[str] = ()) -> tuple[bool, int | None, str]:
    """Launch an allowlisted desktop application without invoking a shell."""
    exe = shutil.which(app_name)
    if not exe:
        cand = Path(app_name)
        if cand.is_file():
            exe = str(cand)
    if not exe:
        return False, None, f"app_not_found:{app_name}"
    cmd = [exe, *[str(a) for a in args]]
    try:
        proc = subprocess.Popen(cmd, shell=False, **hidden_window_creationflags())
        return True, int(proc.pid), f"launched:{Path(exe).name}:{proc.pid}"
    except Exception as exc:
        return False, None, str(exc)[:180]


def _normalize_ronova_drama_level(raw: str, *, allow_auto: bool = False) -> str:
    clean = str(raw or "").strip().lower()
    if allow_auto and (not clean or clean == "auto"):
        return "auto"
    return _RONOVA_DRAMA_ALIASES.get(clean, "auto" if allow_auto else "imperious")


def _ronova_pick_verdict(kind: str, seed: str = "") -> str:
    tpl = RONOVA_ACTION_TEMPLATES.get(kind) or RONOVA_ACTION_TEMPLATES["default"]
    verdicts = tpl["verdicts"]
    digest = hashlib.sha256(f"{kind}:{seed}".encode("utf-8", errors="replace")).digest()
    return str(verdicts[digest[0] % len(verdicts)])


def resolve_ronova_drama_tier(
    kind: str,
    *,
    ring: int = 0,
    count: int = 1,
    bytes_reclaimed: int = 0,
    ram_percent: float = 0.0,
    vagus_regime: str = "baseline",
    error_streak: int = 0,
    drama_override: str = "",
) -> str:
    """Resolve deterministic Ronova drama tier from action stakes and context."""
    override_key = _RONOVA_DRAMA_ALIASES.get(str(drama_override or "").strip().lower())
    if override_key:
        return override_key
    k = str(kind or "").strip().lower()
    n = max(0, int(count))
    if (
        (k in ("reap_process", "reap_orphan") and (float(ram_percent) >= 85.0 or int(ring) == 1))
        or (k == "prune_memories" and n >= 5)
        or (k in ("quarantine_files", "quarantine_clutter", "triage_downloads") and (n >= 5 or int(bytes_reclaimed) >= 50 * 1024 * 1024))
    ):
        tier = "final_verdict"
    elif (
        k in (
            "quarantine_files",
            "quarantine_clutter",
            "triage_downloads",
            "prune_memories",
            "reap_orphan",
            "reap_process",
            "apply_shadow_patch",
            "visual_diagnosis",
            "ghost_shift_brief",
        )
        and (n >= 2 or int(ring) == 1 or k in ("apply_shadow_patch", "visual_diagnosis", "reap_orphan", "reap_process"))
    ):
        tier = "imperious"
    else:
        tier = "surgical"
    if tier == "surgical" and (
        str(vagus_regime or "").strip().lower() in ("night_guardian", "surgical_precision")
        or int(error_streak) >= 3
    ):
        tier = "imperious"
    return tier


def format_ronova_undo_dialog(
    kind: str,
    *,
    restored_count: int = 0,
    target_label: str = "",
    drama_tier: str = "imperious",
) -> str:
    """Build a deterministic Ronova stay-of-execution / resurrection message for undo dialogs."""
    k = str(kind or "").strip().lower()
    tpl = RONOVA_ACTION_TEMPLATES.get(k) or RONOVA_ACTION_TEMPLATES["default"]
    tier = _normalize_ronova_drama_level(drama_tier, allow_auto=False)
    seal = RONOVA_DRAMA_MODIFIERS[tier]["seal"]
    body = str(tpl["undo_reprieve"]).format(
        count=max(0, int(restored_count)),
        target=str(target_label or "the patched file"),
    )
    return f"{body} [{seal}]"


def format_ronova_memory_prune_justification(
    *,
    count: int,
    stale_days: float,
    max_importance: int,
    tension_pruned: int = 0,
    sample_categories: Sequence[str] = (),
    drama_tier: str = "imperious",
    reversible: bool = True,
) -> dict[str, str]:
    """Generate dramatic death-themed Machiavellian reasoning for memory pruning."""
    tier = _normalize_ronova_drama_level(drama_tier, allow_auto=False)
    mod = RONOVA_DRAMA_MODIFIERS[tier]
    n = max(1, int(count))
    cats = [str(c).strip() for c in sample_categories if str(c or "").strip()]
    cat_note = f" [{', '.join(cats[:3])}]" if cats else ""
    tension_note = f" +{int(tension_pruned)} minor tension(s) silenced." if int(tension_pruned) > 0 else ""
    rev_note = " Reversible via Undo/Restore." if reversible else ""
    title = f"Ronova Quietus: Cull {n} stale memory record(s)"[:120]
    justification = (
        f"Ronova consigned {n} stale low-salience memory record(s) "
        f"(>{float(stale_days):.0f}d, imp<={int(max_importance)}){cat_note} to soft quietus."
        f"{tension_note}"
    )
    reasoning = (
        "An archive bloated with dead trivia blinds its sovereign; "
        f"purge minor ghosts to sharpen recall leverage.{rev_note}"
    )
    summary = f"{justification} {reasoning}"
    if len(summary) > 235:
        summary = summary[:232].rstrip() + "..."
    return {
        "title": title,
        "summary": summary,
        "justification": justification,
        "machiavellian_reasoning": f"{reasoning} {mod['machiavellian_maxim']}",
        "undo_dialog": format_ronova_undo_dialog("prune_memories", restored_count=n, drama_tier=tier),
        "drama_tier": tier,
        "seal": str(mod["seal"]),
    }


def format_ronova_action_flavor(
    kind: str,
    *,
    base_title: str,
    base_summary: str,
    ring: int = 0,
    count: int = 1,
    bytes_reclaimed: int = 0,
    ram_percent: float = 0.0,
    vagus_regime: str = "baseline",
    error_streak: int = 0,
    target_label: str = "",
    undoable: bool = False,
    seed: str = "",
    drama_override: str = "",
) -> dict[str, Any]:
    """Attach Ronova death-themed Machiavellian flavor while preserving operational tokens."""
    k = str(kind or "").strip().lower()
    tpl = RONOVA_ACTION_TEMPLATES.get(k) or RONOVA_ACTION_TEMPLATES["default"]
    tier = resolve_ronova_drama_tier(
        k,
        ring=ring,
        count=count,
        bytes_reclaimed=bytes_reclaimed,
        ram_percent=ram_percent,
        vagus_regime=vagus_regime,
        error_streak=error_streak,
        drama_override=drama_override,
    )
    mod = RONOVA_DRAMA_MODIFIERS[tier]
    tag = str(tpl["title_tag"])
    clean_title = str(base_title or "").strip()
    if clean_title.lower().startswith("ronova "):
        full_title = clean_title[:140]
    else:
        full_title = f"{tag}: {clean_title}"[:140]

    verdict = _ronova_pick_verdict(k, seed=seed or clean_title)
    clean_base = str(base_summary or "").strip()
    if "ronova" in clean_base.lower():
        combined_summary = clean_base
    elif clean_base:
        combined_summary = f"[{mod['seal']}] {verdict} {clean_base}"
    else:
        combined_summary = f"[{mod['seal']}] {verdict}"
    if len(combined_summary) > 235:
        combined_summary = combined_summary[:232].rstrip() + "..."

    reasoning = f"{tpl['machiavellian_reasoning']} {mod['machiavellian_maxim']}"
    undo_dialog = (
        format_ronova_undo_dialog(k, restored_count=count, target_label=target_label, drama_tier=tier)
        if undoable
        else ""
    )
    return {
        **RONOVA_SHADE_IDENTITY,
        "kind": k,
        "drama_tier": tier,
        "drama_intensity": float(mod["intensity"]),
        "cadence": str(mod["cadence"]),
        "seal": str(mod["seal"]),
        "title": full_title,
        "summary": combined_summary,
        "justification": verdict,
        "machiavellian_reasoning": reasoning,
        "undo_dialog": undo_dialog,
    }


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path, *, max_bytes: int = 64 * 1024 * 1024) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _is_late_night(dt: datetime) -> bool:
    return 1 <= dt.hour < 5


def check_privacy_blackout(
    *,
    window_title: str = "",
    process_name: str = "",
    active_url: str = "",
    fullscreen_active: bool = False,
    privacy_mode: bool = False,
) -> tuple[bool, str]:
    """Deterministic blackout gate blocking subconscious LLM/vision access during sensitive contexts."""
    if privacy_mode:
        return True, "privacy_mode"
    if fullscreen_active:
        return True, "fullscreen_active"
    blob = " ".join(
        part for part in (str(window_title or ""), str(process_name or ""), str(active_url or "")) if part
    ).lower()
    if not blob:
        return False, ""
    for marker in SENSITIVE_PRIVACY_MARKERS:
        if marker in blob:
            return True, marker
    return False, ""


def classify_regime(process_name: str = "", window_title: str = "") -> str:
    proc = str(process_name or "").strip().lower()
    title = str(window_title or "").strip().lower()
    if any(tok in proc for tok in ("godot", "blender", "unity", "unreal")):
        return "gamedev_3d"
    if any(tok in proc for tok in ("windowsterminal", "wt.exe", "powershell", "pwsh", "cmd.exe", "bash")):
        return "terminal"
    if any(tok in proc for tok in ("code.exe", "cursor.exe", "pycharm", "devenv", "antigravity", "idea64", "webstorm")):
        return "coding"
    if any(tok in proc for tok in ("chrome", "msedge", "firefox", "brave", "arc.exe", "obsidian", "acrobat", "sumatra")):
        if any(tok in title for tok in ("arxiv", "docs", "documentation", "github", "stackoverflow", "pdf", "spec")):
            return "research"
        return "research"
    return "other"


def default_process_scanner() -> list[dict[str, Any]]:
    """Inspect live OS processes on Windows without flashing a console window."""
    if sys.platform != "win32":
        return []
    ps_script = (
        "$now = Get-Date; "
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "$age = 0; if ($_.CreationDate) { $age = [int]($now - $_.CreationDate).TotalSeconds }; "
        "$gp = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
        "$hasWin = $false; if ($gp -and $gp.MainWindowHandle -ne 0) { $hasWin = $true }; "
        "[pscustomobject]@{ "
        "pid = [int]$_.ProcessId; "
        "ppid = [int]$_.ParentProcessId; "
        "name = [string]$_.Name; "
        "rss_mb = [math]::Round(([double]$_.WorkingSetSize / 1MB), 1); "
        "cmdline = [string]$_.CommandLine; "
        "has_window = $hasWin; "
        "age_s = $age "
        "} } | ConvertTo-Json -Compress -Depth 2"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            check=False,
            **hidden_window_creationflags(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, Mapping):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            out.append(
                {
                    "pid": int(item.get("pid") or 0),
                    "ppid": int(item.get("ppid") or 0),
                    "name": str(item.get("name") or ""),
                    "rss_mb": float(item.get("rss_mb") or 0.0),
                    "cmdline": str(item.get("cmdline") or ""),
                    "has_window": bool(item.get("has_window", False)),
                    "age_s": float(item.get("age_s") or 0.0),
                }
            )
        return out
    except Exception:
        logger.debug("Steward process scan failed", exc_info=True)
        return []


def default_process_killer(pid: int, expected_name: str) -> tuple[bool, str]:
    """Terminate a process only after re-verifying PID+name match and non-protected status."""
    target_pid = int(pid or 0)
    exp_name = str(expected_name or "").strip().lower()
    if target_pid <= 4 or not exp_name:
        return False, "invalid_target"
    if target_pid in (os.getpid(), os.getppid()):
        return False, "protected_self_process"
    if exp_name in PROTECTED_PROCESS_NAMES:
        return False, f"protected_process:{exp_name}"
    if sys.platform == "win32":
        verify_cmd = f"(Get-Process -Id {target_pid} -ErrorAction SilentlyContinue).ProcessName"
        try:
            vp = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", verify_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                check=False,
                **hidden_window_creationflags(),
            )
            live_stem = vp.stdout.strip().lower()
            exp_stem = exp_name[:-4] if exp_name.endswith(".exe") else exp_name
            if not live_stem:
                return False, "pid_not_found"
            if live_stem != exp_stem and f"{live_stem}.exe" != exp_name:
                return False, f"pid_name_mismatch:{live_stem}"
            kp = subprocess.run(
                ["taskkill", "/PID", str(target_pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                check=False,
                **hidden_window_creationflags(),
            )
            if kp.returncode == 0:
                return True, f"terminated:{target_pid}"
            return False, (kp.stderr or kp.stdout or f"taskkill_rc_{kp.returncode}").strip()[:180]
        except Exception as exc:
            return False, str(exc)[:180]
    try:
        os.kill(target_pid, signal.SIGTERM)
        return True, f"sigterm:{target_pid}"
    except Exception as exc:
        return False, str(exc)[:180]


def default_dev_port_scanner() -> list[dict[str, Any]]:
    """Inspect local TCP listeners on common developer ports without flashing a console window."""
    if sys.platform != "win32":
        return []
    ports_csv = ",".join(str(p) for p in DEV_MEDIC_PORTS)
    ps_script = (
        f"Get-NetTCPConnection -LocalPort {ports_csv} -State Listen -ErrorAction SilentlyContinue | "
        "ForEach-Object { "
        "$pidVal = [int]$_.OwningProcess; "
        "$gp = Get-Process -Id $pidVal -ErrorAction SilentlyContinue; "
        "[pscustomobject]@{ "
        "port = [int]$_.LocalPort; "
        "pid = $pidVal; "
        "name = if ($gp) { [string]$gp.ProcessName + '.exe' } else { '' } "
        "} } | ConvertTo-Json -Compress -Depth 2"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
            **hidden_window_creationflags(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, Mapping):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        return [
            {
                "port": int(it.get("port") or 0),
                "pid": int(it.get("pid") or 0),
                "name": str(it.get("name") or ""),
            }
            for it in raw
            if isinstance(it, Mapping) and int(it.get("port") or 0) > 0
        ]
    except Exception:
        logger.debug("Steward dev port scan failed", exc_info=True)
        return []


def _default_stats(date_str: str) -> dict[str, Any]:
    return {
        "subconscious_calls_today": 0,
        "subconscious_date": date_str,
        "checkpoints_created": 0,
        "docs_indexed": 0,
        "files_quarantined": 0,
        "files_triaged": 0,
        "memories_pruned": 0,
        "bytes_reclaimed": 0,
        "processes_reaped": 0,
        "dev_ports_flagged": 0,
        "diagnostic_miniapps_spawned": 0,
        "dev_wingman_briefs_emitted": 0,
        "workspace_auto_syncs": 0,
        "ghost_shifts_run": 0,
        "shadow_patches_verified": 0,
        "shadow_patches_applied": 0,
        "speculative_solves_attempted": 0,
        "speculative_solves_verified": 0,
        "speculative_solves_suppressed": 0,
        "visual_diagnoses": 0,
        "proposals_approved": 0,
        "proposals_dismissed": 0,
        "actions_undone": 0,
        "privacy_blackouts": 0,
        "foreground_yields": 0,
        "proactive_ticks_run": 0,
        "proactive_patterns_detected": 0,
        "proactive_proposals_staged": 0,
        "skills_crystallized": 0,
        "automations_suggested_approved": 0,
    }


def discover_targeted_tests(
    ws_root: Path,
    dirty_files: Sequence[str],
    *,
    max_tests: int = 6,
) -> list[str]:
    """Map dirty Python files to targeted pytest files via naming convention and AST reverse-import scan."""
    found: list[str] = []
    seen: set[str] = set()
    target_modules: set[str] = set()
    target_stems: set[str] = set()

    for rel in dirty_files:
        norm = str(rel or "").replace("\\", "/").lstrip("./")
        if not norm.endswith(".py"):
            continue
        base = Path(norm).name
        if (base.startswith("test_") or base.endswith("_test.py")) and (ws_root / norm).is_file():
            if norm not in seen:
                seen.add(norm)
                found.append(norm)
            continue
        stem = Path(norm).stem
        if stem and stem != "__init__":
            target_stems.add(stem)
        dotted = norm[:-3].replace("/", ".")
        if dotted.endswith(".__init__"):
            dotted = dotted[: -len(".__init__")]
        if dotted:
            target_modules.add(dotted)

    tests_dir = ws_root / "tests"
    for stem in sorted(target_stems):
        direct = f"tests/test_{stem}.py"
        if (ws_root / direct).is_file() and direct not in seen:
            seen.add(direct)
            found.append(direct)

    if len(found) < max_tests and tests_dir.is_dir() and (target_modules or target_stems):
        for tf in sorted(tests_dir.rglob("test_*.py")):
            if len(found) >= max_tests:
                break
            rel_tf = tf.relative_to(ws_root).as_posix()
            if rel_tf in seen:
                continue
            try:
                src = tf.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src, filename=rel_tf)
            except Exception:
                continue
            matched = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        nm = str(alias.name or "")
                        if nm in target_modules or nm in target_stems or any(nm.startswith(f"{m}.") for m in target_modules):
                            matched = True
                            break
                elif isinstance(node, ast.ImportFrom):
                    mod = str(node.module or "")
                    if mod in target_modules or mod in target_stems or any(mod.startswith(f"{m}.") for m in target_modules):
                        matched = True
                    else:
                        for alias in node.names:
                            full = f"{mod}.{alias.name}" if mod else str(alias.name or "")
                            if full in target_modules or alias.name in target_stems:
                                matched = True
                                break
                if matched:
                    seen.add(rel_tf)
                    found.append(rel_tf)
                    break

    return found[: max(1, int(max_tests))]


def discover_imported_source_files(
    ws_root: Path,
    test_rel_paths: Sequence[str],
    *,
    max_files: int = 6,
) -> list[str]:
    """Resolve workspace Python source files imported by failing test files via AST scan."""
    found: list[str] = []
    seen: set[str] = set()
    root_resolved = ws_root.resolve(strict=False)

    def _is_test_rel(rel_p: str) -> bool:
        nm = Path(rel_p).name.lower()
        return nm.startswith("test_") or nm.endswith("_test.py")

    def _try_module(mod_name: str) -> str | None:
        clean = str(mod_name or "").strip().strip(".")
        if not clean:
            return None
        parts = clean.split(".")
        candidates = (
            Path(*parts).with_suffix(".py"),
            Path(*parts) / "__init__.py",
        )
        for cand_rel in candidates:
            rel_posix = cand_rel.as_posix()
            if _is_test_rel(rel_posix):
                continue
            parts_low = [p.lower() for p in rel_posix.split("/")]
            if any(p in (".kiri_shadow", ".venv", "venv", "site-packages", "__pycache__") for p in parts_low):
                continue
            abs_p = (root_resolved / cand_rel).resolve(strict=False)
            try:
                norm_rel = abs_p.relative_to(root_resolved).as_posix()
            except ValueError:
                continue
            if abs_p.is_file() and not abs_p.is_symlink():
                return norm_rel
        return None

    for rel in test_rel_paths:
        if len(found) >= max_files:
            break
        norm = str(rel or "").replace("\\", "/").lstrip("./")
        if not norm.endswith(".py"):
            continue
        tf = (root_resolved / norm).resolve(strict=False)
        try:
            tf.relative_to(root_resolved)
        except ValueError:
            continue
        if not tf.is_file():
            continue
        try:
            tree = ast.parse(tf.read_text(encoding="utf-8", errors="replace"), filename=norm)
        except Exception:
            continue
        for node in ast.walk(tree):
            if len(found) >= max_files:
                break
            mod_cands: list[str] = []
            if isinstance(node, ast.Import):
                for alias in node.names:
                    nm = str(alias.name or "")
                    if nm:
                        mod_cands.append(nm)
            elif isinstance(node, ast.ImportFrom):
                base_mod = str(node.module or "")
                if base_mod:
                    mod_cands.append(base_mod)
                    for alias in node.names:
                        an = str(alias.name or "")
                        if an and an != "*":
                            mod_cands.append(f"{base_mod}.{an}")
            for mc in mod_cands:
                resolved = _try_module(mc)
                if resolved and resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
                    if len(found) >= max_files:
                        break
    return found[: max(1, int(max_files))]


def _parse_patch_candidates(raw_text: str) -> list[dict[str, str]]:
    """Extract up to 2 structured patch candidates from Key-2 LLM output."""
    txt = str(raw_text or "").strip()
    if not txt:
        return []
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", txt, flags=re.IGNORECASE)
    blob = fence.group(1) if fence else ""
    if not blob:
        brace = re.search(r"\{[\s\S]*\}", txt)
        blob = brace.group(0) if brace else ""
    if not blob:
        return []
    try:
        parsed = json.loads(blob)
    except json.JSONDecodeError:
        return []
    raw_list = parsed.get("candidates") if isinstance(parsed, Mapping) else None
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        f_rel = str(item.get("file") or "").replace("\\", "/").lstrip("./").strip()
        search_s = str(item.get("search") or "")
        replace_s = str(item.get("replace") or "")
        if f_rel and search_s and search_s != replace_s:
            out.append(
                {
                    "file": f_rel,
                    "search": search_s,
                    "replace": replace_s,
                    "rationale": str(item.get("rationale") or "Verified shadow fix").strip()[:220],
                }
            )
        if len(out) >= 2:
            break
    return out


def _run_pytest_in_shadow(
    shadow_dir: Path,
    test_rel_paths: Sequence[str],
    *,
    timeout_s: float = 30.0,
) -> tuple[bool, str]:
    """Run targeted pytest inside detached shadow worktree with strict timeout and zero console popups."""
    if not test_rel_paths:
        return True, ""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{shadow_dir}{os.pathsep}{existing_pp}" if existing_pp else str(shadow_dir)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *list(test_rel_paths), "-x", "-q", "--tb=short"],
            cwd=str(shadow_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5.0, float(timeout_s)),
            check=False,
            **hidden_window_creationflags(),
        )
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, combined[-1800:]
    except subprocess.TimeoutExpired:
        return False, f"Shadow pytest timed out after {timeout_s:.0f}s"
    except Exception as exc:
        return False, str(exc)[:300]


def _default_screen_capturer() -> Any:
    from core.vision import capture_screen_on_demand

    return capture_screen_on_demand(max_dimension=1440, quality=78, max_bytes=650_000)


def _git_status_dirty(ws_path: Path) -> tuple[bool, list[str], str, str]:
    """Return (is_git_repo, dirty_rel_paths, porcelain_raw, diff_stat)."""
    if not ws_path.is_dir():
        return False, [], "", ""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(ws_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
            **hidden_window_creationflags(),
        )
        if top.returncode != 0 or not top.stdout.strip():
            return False, [], "", ""
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(ws_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            check=False,
            **hidden_window_creationflags(),
        )
        if proc.returncode != 0:
            return True, [], "", ""
        porcelain = proc.stdout or ""
        dirty: list[str] = []
        for raw_ln in porcelain.splitlines():
            if len(raw_ln) < 4:
                continue
            rel = raw_ln[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel.startswith('"') and rel.endswith('"') and len(rel) >= 2:
                rel = rel[1:-1]
            if rel and not rel.startswith(".kiri_shadow"):
                dirty.append(rel)
        diff_stat = ""
        if dirty:
            ds = subprocess.run(
                ["git", "diff", "--stat"],
                cwd=str(ws_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                check=False,
                **hidden_window_creationflags(),
            )
            if ds.returncode == 0:
                diff_stat = (ds.stdout or "").strip()[:1200]
        return True, dirty, porcelain, diff_stat
    except Exception:
        return False, [], "", ""


_EPHEMERAL_NOISE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:\b(?:mtg|bb|ov|run|trial|ouro|job|sess|session|req|tmp)-[0-9a-f]{6,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\bexecute\s+accord\b)"
)
_HEX_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_DURATION_IN_RE: Final[re.Pattern[str]] = re.compile(r"\s+in\s+\d+(?:\.\d+)?(?:ms|s|m)\b", re.IGNORECASE)
_ISO_TS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_LINE_NUM_RE: Final[re.Pattern[str]] = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_ERROR_TYPE_RE: Final[re.Pattern[str]] = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning|Timeout|Fault))\b")
_PROACTIVE_ACTION_TYPES: Final[frozenset[str]] = frozenset(
    {"skill_crystallization", "automation_suggestion", "workspace_sync"}
)


def _normalize_command_token(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    txt = _HEX_ADDR_RE.sub("0xADDR", txt)
    txt = _DURATION_IN_RE.sub("", txt)
    return " ".join(txt.split())[:160]


def _normalize_error_signature(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    # Prefer the most informative error line when given a multiline traceback.
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    chosen = lines[-1] if lines else txt
    for ln in reversed(lines):
        if _ERROR_TYPE_RE.search(ln):
            chosen = ln
            break
    chosen = _ISO_TS_RE.sub("<ts>", chosen)
    chosen = _HEX_ADDR_RE.sub("0xADDR", chosen)
    chosen = _DURATION_IN_RE.sub("", chosen)
    chosen = _LINE_NUM_RE.sub("line <n>", chosen)
    return " ".join(chosen.split())[:180]


def _is_ephemeral_or_sensitive_text(text: str) -> bool:
    s = str(text or "")
    if not s.strip():
        return False
    if check_privacy_blackout(window_title=s)[0]:
        return True
    return bool(_EPHEMERAL_NOISE_RE.search(s))


def _short_sig_hash(prefix: str, value: str) -> str:
    digest = hashlib.sha256(str(value or "").encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{prefix}:{digest}"


def _derive_sequence_label(steps: Sequence[str]) -> str:
    parts: list[str] = []
    for step in steps[:3]:
        tokens = str(step or "").strip().split()
        if not tokens:
            continue
        head = Path(tokens[0]).name
        parts.append(head if len(tokens) == 1 else f"{head} {tokens[1]}")
    label = " → ".join(parts) if parts else "Repeated Workflow"
    return label[:80]


def _normalize_ws_key(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    try:
        return os.path.normcase(str(Path(clean).resolve(strict=False)))
    except Exception:
        return os.path.normcase(clean)


@dataclass(frozen=True, slots=True)
class WorkspaceEvent:
    """Normalized workspace/OS signal captured by ProactiveOSMonitor."""

    kind: str
    name: str
    ts: float
    workspace: str = ""
    path: str = ""
    source: str = "monitor"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "ts": float(self.ts),
            "workspace": self.workspace,
            "path": self.path,
            "source": self.source,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, default_ts: float = 0.0) -> WorkspaceEvent:
        kind = str(data.get("kind") or data.get("type") or data.get("event_type") or "manual_op").strip().lower()
        name = str(
            data.get("name")
            or data.get("command")
            or data.get("operation")
            or data.get("signature")
            or data.get("error")
            or data.get("action")
            or ""
        ).strip()
        workspace = str(
            data.get("workspace")
            or data.get("workspace_path")
            or data.get("root_path")
            or ""
        ).strip()
        path = str(data.get("path") or data.get("file_path") or "").strip()
        source = str(data.get("source") or "monitor").strip() or "monitor"
        raw_ts = data.get("ts")
        if raw_ts is None or isinstance(raw_ts, bool):
            ts_val = float(default_ts)
        else:
            try:
                ts_val = float(raw_ts)
            except (TypeError, ValueError):
                ts_val = float(default_ts)
        raw_meta = data.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        for extra_k in ("process", "app", "status", "ok", "title", "category", "event_type"):
            if extra_k in data and extra_k not in meta and data.get(extra_k) is not None:
                meta[extra_k] = data.get(extra_k)
        return cls(
            kind=kind,
            name=name,
            ts=ts_val,
            workspace=workspace,
            path=path,
            source=source,
            metadata=meta,
        )


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    """Point-in-time summary of workspace activity and indexed state."""

    captured_at: float
    captured_iso: str
    active_workspace: str
    known_workspaces: tuple[str, ...]
    indexed_files_count: int
    indexed_chunks_count: int
    recent_file_changes: tuple[dict[str, Any], ...]
    recent_events: tuple[WorkspaceEvent, ...]
    event_counts_by_kind: dict[str, int]
    command_sequence: tuple[str, ...]
    error_signatures: tuple[str, ...]
    manual_operations: tuple[str, ...]
    workspace_focus_history: tuple[dict[str, Any], ...]
    window_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "captured_at": float(self.captured_at),
            "captured_iso": self.captured_iso,
            "active_workspace": self.active_workspace,
            "known_workspaces": list(self.known_workspaces),
            "indexed_files_count": int(self.indexed_files_count),
            "indexed_chunks_count": int(self.indexed_chunks_count),
            "recent_file_changes": [dict(c) for c in self.recent_file_changes],
            "recent_events": [ev.to_dict() for ev in self.recent_events],
            "event_counts_by_kind": dict(self.event_counts_by_kind),
            "command_sequence": list(self.command_sequence),
            "error_signatures": list(self.error_signatures),
            "manual_operations": list(self.manual_operations),
            "workspace_focus_history": [dict(f) for f in self.workspace_focus_history],
            "window_seconds": float(self.window_seconds),
        }


@dataclass(frozen=True, slots=True)
class DetectedPattern:
    """Actionable pattern extracted from a WorkspaceSnapshot."""

    pattern_type: str
    signature: str
    title: str
    summary: str
    occurrences: int
    confidence: float
    workspace: str = ""
    steps: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pattern_type": self.pattern_type,
            "signature": self.signature,
            "title": self.title,
            "summary": self.summary,
            "occurrences": int(self.occurrences),
            "confidence": float(self.confidence),
            "workspace": self.workspace,
            "steps": list(self.steps),
            "evidence": dict(self.evidence),
        }


@dataclass(slots=True)
class StewardProposal:
    """Typed proactive Steward proposal ready for approval/execution."""

    action_type: str
    title: str
    summary: str
    confidence: float
    dedupe_key: str
    pattern_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    verified_value: float = 0.78
    flow_depth: float = 0.20
    id: str = ""
    status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action_type": self.action_type,
            "kind": self.action_type,
            "title": self.title,
            "summary": self.summary,
            "confidence": float(self.confidence),
            "dedupe_key": self.dedupe_key,
            "pattern_type": self.pattern_type,
            "payload": dict(self.payload),
            "verified_value": float(self.verified_value),
            "flow_depth": float(self.flow_depth),
            "status": self.status,
        }


class ProactiveOSMonitor:
    """Event-driven monitor buffering workspace/indexer/error signals with zero polling threads."""

    def __init__(
        self,
        *,
        indexer: Any = None,
        state: Any = None,
        bus: Any = None,
        clock: Callable[[], float] = time.monotonic,
        now_dt_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_events: int = 400,
        window_seconds: float = 3600.0,
        known_workspaces_provider: Callable[[], Sequence[Path]] | None = None,
    ) -> None:
        self._indexer: Any = None
        self._state = state
        self._bus = bus
        self._clock = clock
        self._now_dt_provider = now_dt_provider
        self._max_events = max(20, int(max_events))
        self._window_seconds = max(10.0, float(window_seconds))
        self._known_workspaces_provider = known_workspaces_provider
        self._records: deque[tuple[WorkspaceEvent, float, bool]] = deque(maxlen=self._max_events)
        self._last_indexer_seq: int = 0
        self._indexer_unsub: Callable[[], None] | None = None
        self._last_snapshot: WorkspaceSnapshot | None = None
        self._lock = threading.RLock()
        if indexer is not None:
            self.attach_indexer(indexer)

    @property
    def last_snapshot(self) -> WorkspaceSnapshot | None:
        with self._lock:
            return self._last_snapshot

    def attach_indexer(self, indexer: Any) -> bool:
        """Subscribe to an indexer's change hook if supported (no polling)."""
        with self._lock:
            self.detach_indexer()
            self._indexer = indexer
            if indexer is not None and hasattr(indexer, "register_change_hook"):
                try:
                    unsub = indexer.register_change_hook(self._on_indexer_change)
                    if callable(unsub):
                        self._indexer_unsub = unsub
                        return True
                except Exception:
                    logger.debug("ProactiveOSMonitor failed attaching indexer hook", exc_info=True)
        return False

    def detach_indexer(self) -> None:
        with self._lock:
            unsub = self._indexer_unsub
            self._indexer_unsub = None
        if callable(unsub):
            try:
                unsub()
            except Exception:
                pass

    def _on_indexer_change(self, change: Mapping[str, Any]) -> None:
        if not isinstance(change, Mapping):
            return
        seq_raw = change.get("seq")
        if isinstance(seq_raw, int) and not isinstance(seq_raw, bool):
            with self._lock:
                if seq_raw <= self._last_indexer_seq:
                    return
                self._last_indexer_seq = seq_raw

        ev_type = str(change.get("event_type") or change.get("status") or "file_indexed").strip().lower()
        root_path = str(change.get("root_path") or "").strip()
        raw_ts = change.get("ts")
        has_ts = isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
        ts_val = float(raw_ts) if has_ts else self._clock()

        if ev_type == "root_indexed":
            indexed_files = [str(p) for p in (change.get("indexed_files") or ()) if str(p).strip()]
            removed_files = [str(p) for p in (change.get("removed_files") or ()) if str(p).strip()]
            if indexed_files or removed_files:
                for fp in indexed_files[:25]:
                    self.record_file_change(
                        fp,
                        workspace=root_path,
                        action="indexed",
                        source="indexer",
                        ts=ts_val if has_ts else None,
                    )
                for fp in removed_files[:25]:
                    self.record_file_change(
                        fp,
                        workspace=root_path,
                        action="removed",
                        source="indexer",
                        ts=ts_val if has_ts else None,
                    )
            else:
                self.record_file_change(
                    root_path,
                    workspace=root_path,
                    action="root_indexed",
                    source="indexer",
                    ts=ts_val if has_ts else None,
                    metadata={
                        "files_indexed": int(change.get("files_indexed") or 0),
                        "files_removed": int(change.get("files_removed") or 0),
                        "chunks_indexed": int(change.get("chunks_indexed") or 0),
                    },
                )
        else:
            fp = str(change.get("file_path") or root_path).strip()
            action = "removed" if ev_type == "file_removed" else "indexed"
            self.record_file_change(
                fp,
                workspace=root_path,
                action=action,
                source="indexer",
                ts=ts_val if has_ts else None,
                metadata={"chunks_indexed": int(change.get("chunks_indexed") or 0)},
            )

    def _pull_indexer_changes(self) -> None:
        indexer = self._indexer
        if indexer is None and self._state is not None:
            indexer = getattr(self._state, "indexer", None) or getattr(self._state, "knowledge_indexer", None)
        if indexer is None or not hasattr(indexer, "get_recent_changes"):
            return
        with self._lock:
            since_seq = self._last_indexer_seq
        try:
            changes = indexer.get_recent_changes(since_seq=since_seq, limit=100) or []
        except Exception:
            logger.debug("ProactiveOSMonitor failed pulling indexer changes", exc_info=True)
            return
        for ch in changes:
            if isinstance(ch, Mapping):
                self._on_indexer_change(ch)

    def record_event(self, event: WorkspaceEvent | Mapping[str, Any]) -> WorkspaceEvent | None:
        """Record a normalized workspace signal after privacy blackout filtering."""
        now_m = self._clock()
        if isinstance(event, WorkspaceEvent):
            ev = event
            has_explicit_ts = True
        elif isinstance(event, Mapping):
            has_explicit_ts = (
                event.get("ts") is not None
                and not isinstance(event.get("ts"), bool)
            )
            ev = WorkspaceEvent.from_mapping(event, default_ts=now_m)
        else:
            return None

        proc_meta = str(ev.metadata.get("process") or ev.metadata.get("app") or "")
        blocked, _reason = check_privacy_blackout(
            window_title=ev.name,
            process_name=proc_meta,
            active_url=ev.path,
        )
        if blocked:
            return None
        with self._lock:
            self._records.append((ev, now_m, has_explicit_ts))
        return ev

    def ingest_events(self, events: Sequence[WorkspaceEvent | Mapping[str, Any]]) -> list[WorkspaceEvent]:
        accepted: list[WorkspaceEvent] = []
        for raw in events or ():
            ev = self.record_event(raw)
            if ev is not None:
                accepted.append(ev)
        return accepted

    def record_command(
        self,
        command: str,
        *,
        workspace: str = "",
        source: str = "terminal",
        ts: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceEvent | None:
        clean = str(command or "").strip()
        if not clean:
            return None
        payload: dict[str, Any] = {
            "kind": "command",
            "name": clean,
            "workspace": str(workspace or ""),
            "source": str(source or "terminal"),
            "metadata": dict(metadata or {}),
        }
        if ts is not None:
            payload["ts"] = float(ts)
        return self.record_event(payload)

    def record_error(
        self,
        error_text: str,
        *,
        source: str = "steward",
        workspace: str = "",
        ts: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceEvent | None:
        clean = str(error_text or "").strip()
        if not clean:
            return None
        payload: dict[str, Any] = {
            "kind": "error",
            "name": clean,
            "workspace": str(workspace or ""),
            "source": str(source or "steward"),
            "metadata": dict(metadata or {}),
        }
        if ts is not None:
            payload["ts"] = float(ts)
        return self.record_event(payload)

    def record_manual_operation(
        self,
        operation: str,
        *,
        workspace: str = "",
        path: str = "",
        source: str = "user",
        ts: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceEvent | None:
        clean = str(operation or "").strip()
        if not clean:
            return None
        payload: dict[str, Any] = {
            "kind": "manual_op",
            "name": clean,
            "workspace": str(workspace or ""),
            "path": str(path or ""),
            "source": str(source or "user"),
            "metadata": dict(metadata or {}),
        }
        if ts is not None:
            payload["ts"] = float(ts)
        return self.record_event(payload)

    def record_file_change(
        self,
        file_path: str,
        *,
        workspace: str = "",
        action: str = "modified",
        source: str = "indexer",
        ts: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceEvent | None:
        fp = str(file_path or "").strip()
        if not fp:
            return None
        meta = dict(metadata or {})
        meta.setdefault("action", str(action or "modified"))
        payload: dict[str, Any] = {
            "kind": "file_change",
            "name": Path(fp).name or fp,
            "workspace": str(workspace or ""),
            "path": fp,
            "source": str(source or "indexer"),
            "metadata": meta,
        }
        if ts is not None:
            payload["ts"] = float(ts)
        return self.record_event(payload)

    def record_workspace_signal(
        self,
        workspace: str,
        *,
        process: str = "",
        title: str = "",
        source: str = "window",
        ts: float | None = None,
    ) -> WorkspaceEvent | None:
        ws = str(workspace or "").strip()
        if not ws:
            return None
        payload: dict[str, Any] = {
            "kind": "window_focus",
            "name": str(title or Path(ws).name or ws),
            "workspace": ws,
            "source": str(source or "window"),
            "metadata": {"process": str(process or ""), "title": str(title or "")},
        }
        if ts is not None:
            payload["ts"] = float(ts)
        return self.record_event(payload)

    def poll_workspace_signals(
        self,
        *,
        active_workspace: str | Path | None = None,
        now_ts: float | None = None,
    ) -> WorkspaceSnapshot:
        """Pull unseen indexer change records and build a point-in-time WorkspaceSnapshot."""
        self._pull_indexer_changes()

        eff_now = float(now_ts) if now_ts is not None else float(self._clock())
        cutoff_explicit = eff_now - self._window_seconds
        domain_gap = max(self._window_seconds * 10.0, 86400.0)

        with self._lock:
            records = list(self._records)

        foreign_ts = [
            ev.ts
            for ev, _ing, has_exp in records
            if has_exp and abs(eff_now - ev.ts) > domain_gap
        ]
        max_foreign_ts = max(foreign_ts) if foreign_ts else None

        active_events: list[WorkspaceEvent] = []
        for ev, ingested_at, has_exp in records:
            if now_ts is not None:
                if ev.ts >= cutoff_explicit:
                    active_events.append(ev)
            elif has_exp and max_foreign_ts is not None and abs(eff_now - ev.ts) > domain_gap:
                if ev.ts >= (max_foreign_ts - self._window_seconds) and ingested_at >= cutoff_explicit:
                    active_events.append(ev)
            else:
                if ev.ts >= cutoff_explicit:
                    active_events.append(ev)

        if active_workspace is not None:
            active_ws = str(active_workspace).strip()
        elif self._state is not None:
            active_ws = str(getattr(self._state, "active_workspace_path", "") or "").strip()
        else:
            active_ws = ""

        known_ws: list[str] = []
        if callable(self._known_workspaces_provider):
            try:
                known_ws = [str(p) for p in (self._known_workspaces_provider() or ())]
            except Exception:
                known_ws = []

        indexed_files_count = 0
        indexed_chunks_count = 0
        indexer = self._indexer
        if indexer is None and self._state is not None:
            indexer = getattr(self._state, "indexer", None) or getattr(self._state, "knowledge_indexer", None)
        if indexer is not None and hasattr(indexer, "get_status"):
            try:
                idx_st = indexer.get_status() or {}
                if isinstance(idx_st, Mapping):
                    indexed_files_count = int(idx_st.get("total_files") or 0)
                    indexed_chunks_count = int(idx_st.get("total_chunks") or 0)
            except Exception:
                pass

        counts_by_kind: dict[str, int] = {}
        command_seq: list[str] = []
        error_sigs: list[str] = []
        manual_ops: list[str] = []
        file_changes: list[dict[str, Any]] = []
        focus_history: list[dict[str, Any]] = []

        for ev in active_events:
            counts_by_kind[ev.kind] = counts_by_kind.get(ev.kind, 0) + 1
            if ev.kind == "command" and ev.name:
                command_seq.append(ev.name)
            elif ev.kind == "error" and ev.name:
                error_sigs.append(ev.name)
            elif ev.kind == "manual_op" and ev.name:
                manual_ops.append(ev.name)
            elif ev.kind == "file_change":
                file_changes.append(
                    {
                        "path": ev.path or ev.name,
                        "name": ev.name,
                        "workspace": ev.workspace,
                        "action": str(ev.metadata.get("action") or "modified"),
                        "ts": ev.ts,
                        "source": ev.source,
                    }
                )
            elif ev.kind == "window_focus":
                focus_history.append(
                    {
                        "workspace": ev.workspace,
                        "title": ev.name,
                        "process": str(ev.metadata.get("process") or ""),
                        "ts": ev.ts,
                    }
                )

        captured_iso = self._now_dt_provider().astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        snap = WorkspaceSnapshot(
            captured_at=eff_now,
            captured_iso=captured_iso,
            active_workspace=active_ws,
            known_workspaces=tuple(known_ws),
            indexed_files_count=indexed_files_count,
            indexed_chunks_count=indexed_chunks_count,
            recent_file_changes=tuple(file_changes[-60:]),
            recent_events=tuple(active_events),
            event_counts_by_kind=counts_by_kind,
            command_sequence=tuple(command_seq),
            error_signatures=tuple(error_sigs),
            manual_operations=tuple(manual_ops),
            workspace_focus_history=tuple(focus_history[-40:]),
            window_seconds=self._window_seconds,
        )
        with self._lock:
            self._last_snapshot = snap
        return snap

    capture_snapshot = poll_workspace_signals

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            last = self._last_snapshot
            return {
                "buffered_events": len(self._records),
                "window_seconds": self._window_seconds,
                "indexer_hook_attached": self._indexer_unsub is not None,
                "last_indexer_seq": self._last_indexer_seq,
                "last_snapshot_iso": last.captured_iso if last is not None else "",
                "last_event_counts": dict(last.event_counts_by_kind) if last is not None else {},
            }


class PatternDetector:
    """Deterministic pattern detector for command sequences, error signatures, manual ops, and workspace drift."""

    def __init__(
        self,
        *,
        min_sequence_repeats: int = 2,
        min_sequence_len: int = 2,
        max_sequence_len: int = 4,
        min_error_repeats: int = 2,
        min_manual_repeats: int = 3,
        min_workspace_signals: int = 2,
        min_confidence: float = 0.50,
    ) -> None:
        self._min_sequence_repeats = max(2, int(min_sequence_repeats))
        self._min_sequence_len = max(2, int(min_sequence_len))
        self._max_sequence_len = max(self._min_sequence_len, int(max_sequence_len))
        self._min_error_repeats = max(2, int(min_error_repeats))
        self._min_manual_repeats = max(2, int(min_manual_repeats))
        self._min_workspace_signals = max(2, int(min_workspace_signals))
        self._min_confidence = max(0.0, min(1.0, float(min_confidence)))

    @staticmethod
    def _count_non_overlapping(seq: Sequence[str], ngram: tuple[str, ...]) -> int:
        n = len(ngram)
        count = 0
        idx = 0
        limit = len(seq) - n
        while idx <= limit:
            if tuple(seq[idx : idx + n]) == ngram:
                count += 1
                idx += n
            else:
                idx += 1
        return count

    @staticmethod
    def _is_subsequence_of(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
        n = len(short)
        if n >= len(long):
            return False
        for i in range(len(long) - n + 1):
            if long[i : i + n] == short:
                return True
        return False

    def detect(self, snapshot: WorkspaceSnapshot) -> list[DetectedPattern]:
        patterns: list[DetectedPattern] = []

        # 1. Repeated command sequences (longest first, non-overlapping)
        cmd_tokens: list[str] = []
        cmd_workspaces: dict[str, list[str]] = {}
        cmd_ev_list = [ev for ev in snapshot.recent_events if ev.kind == "command"]
        if cmd_ev_list:
            for ev in cmd_ev_list:
                norm = _normalize_command_token(ev.name)
                if not norm or _is_ephemeral_or_sensitive_text(norm):
                    continue
                cmd_tokens.append(norm)
                if ev.workspace:
                    cmd_workspaces.setdefault(norm, []).append(ev.workspace)
        else:
            for raw_cmd in snapshot.command_sequence:
                norm = _normalize_command_token(raw_cmd)
                if norm and not _is_ephemeral_or_sensitive_text(norm):
                    cmd_tokens.append(norm)

        selected_seqs: list[tuple[tuple[str, ...], int]] = []
        cmds_in_sequences: set[str] = set()
        if len(cmd_tokens) >= self._min_sequence_len * self._min_sequence_repeats:
            for k in range(self._max_sequence_len, self._min_sequence_len - 1, -1):
                if len(cmd_tokens) < k * self._min_sequence_repeats:
                    continue
                seen_ngrams: set[tuple[str, ...]] = set()
                cands: list[tuple[int, tuple[str, ...]]] = []
                for i in range(len(cmd_tokens) - k + 1):
                    ng = tuple(cmd_tokens[i : i + k])
                    if ng in seen_ngrams:
                        continue
                    seen_ngrams.add(ng)
                    if len(set(ng)) < 2:
                        continue
                    occ = self._count_non_overlapping(cmd_tokens, ng)
                    if occ >= self._min_sequence_repeats:
                        cands.append((occ, ng))
                cands.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
                for occ, ng in cands:
                    if any(
                        self._is_subsequence_of(ng, prev_ng) and prev_occ >= occ
                        for prev_ng, prev_occ in selected_seqs
                    ):
                        continue
                    selected_seqs.append((ng, occ))
                    cmds_in_sequences.update(ng)
                    conf = min(0.96, round(0.55 + 0.12 * (occ - 1) + 0.05 * (len(ng) - 1), 3))
                    ws_hits: list[str] = []
                    for step in ng:
                        ws_hits.extend(cmd_workspaces.get(step, ()))
                    top_ws = Counter(ws_hits).most_common(1)[0][0] if ws_hits else snapshot.active_workspace
                    seq_label = _derive_sequence_label(ng)
                    patterns.append(
                        DetectedPattern(
                            pattern_type="repeated_command_sequence",
                            signature=_short_sig_hash("seq", " | ".join(ng)),
                            title=f"Repeated workflow: {seq_label}",
                            summary=f"Detected {occ} repetitions of a {len(ng)}-step command sequence: {' -> '.join(ng[:4])}.",
                            occurrences=occ,
                            confidence=conf,
                            workspace=top_ws,
                            steps=ng,
                            evidence={"commands": list(ng), "sequence_length": len(ng)},
                        )
                    )

        # 2. Repeated error signatures (vision / steward / tool logs)
        err_groups: dict[str, dict[str, Any]] = {}
        err_ev_list = [ev for ev in snapshot.recent_events if ev.kind == "error"]
        if err_ev_list:
            for ev in err_ev_list:
                sig_txt = _normalize_error_signature(ev.name)
                if not sig_txt or _is_ephemeral_or_sensitive_text(sig_txt):
                    continue
                grp = err_groups.setdefault(
                    sig_txt.lower(),
                    {"signature_text": sig_txt, "count": 0, "sources": set(), "workspaces": [], "processes": []},
                )
                grp["count"] += 1
                grp["sources"].add(ev.source)
                if ev.workspace:
                    grp["workspaces"].append(ev.workspace)
                proc = str(ev.metadata.get("process") or ev.metadata.get("app") or "").strip()
                if proc:
                    grp["processes"].append(proc)
        else:
            for raw_err in snapshot.error_signatures:
                sig_txt = _normalize_error_signature(raw_err)
                if not sig_txt or _is_ephemeral_or_sensitive_text(sig_txt):
                    continue
                grp = err_groups.setdefault(
                    sig_txt.lower(),
                    {"signature_text": sig_txt, "count": 0, "sources": set(["steward"]), "workspaces": [], "processes": []},
                )
                grp["count"] += 1

        for grp in err_groups.values():
            occ = int(grp["count"])
            if occ < self._min_error_repeats:
                continue
            sig_txt = str(grp["signature_text"])
            sources = sorted(str(s) for s in grp["sources"])
            conf = min(0.95, round(0.60 + 0.10 * (occ - 1) + (0.05 if "vision" in sources else 0.0), 3))
            top_ws = Counter(grp["workspaces"]).most_common(1)[0][0] if grp["workspaces"] else snapshot.active_workspace
            top_proc = Counter(grp["processes"]).most_common(1)[0][0] if grp["processes"] else ""
            patterns.append(
                DetectedPattern(
                    pattern_type="repeated_error_signature",
                    signature=_short_sig_hash("err", sig_txt.lower()),
                    title=f"Recurring error ({occ}x): {sig_txt[:72]}",
                    summary=f"Error signature recurred {occ} times across {', '.join(sources)}: {sig_txt[:140]}.",
                    occurrences=occ,
                    confidence=conf,
                    workspace=top_ws,
                    steps=(f"Inspect recurring error: {sig_txt[:120]}",),
                    evidence={
                        "error_signature": sig_txt,
                        "sources": sources,
                        "process": top_proc,
                    },
                )
            )

        # 3. High-frequency manual operations & standalone repeated commands
        manual_groups: dict[str, dict[str, Any]] = {}
        manual_ev_list = [ev for ev in snapshot.recent_events if ev.kind == "manual_op"]
        if manual_ev_list:
            for ev in manual_ev_list:
                op_txt = _normalize_command_token(ev.name)
                if not op_txt or _is_ephemeral_or_sensitive_text(op_txt):
                    continue
                grp = manual_groups.setdefault(op_txt.lower(), {"op": op_txt, "count": 0, "workspaces": []})
                grp["count"] += 1
                if ev.workspace:
                    grp["workspaces"].append(ev.workspace)
        else:
            for raw_op in snapshot.manual_operations:
                op_txt = _normalize_command_token(raw_op)
                if not op_txt or _is_ephemeral_or_sensitive_text(op_txt):
                    continue
                grp = manual_groups.setdefault(op_txt.lower(), {"op": op_txt, "count": 0, "workspaces": []})
                grp["count"] += 1

        # Include single repeated commands not already covered by multi-step sequences
        cmd_counts = Counter(cmd_tokens)
        for cmd_txt, cnt in cmd_counts.items():
            if cnt >= self._min_manual_repeats and cmd_txt not in cmds_in_sequences:
                grp = manual_groups.setdefault(cmd_txt.lower(), {"op": cmd_txt, "count": 0, "workspaces": []})
                grp["count"] = max(int(grp["count"]), int(cnt))
                grp["workspaces"].extend(cmd_workspaces.get(cmd_txt, ()))

        for grp in manual_groups.values():
            occ = int(grp["count"])
            if occ < self._min_manual_repeats:
                continue
            op_txt = str(grp["op"])
            conf = min(0.94, round(0.55 + 0.08 * (occ - self._min_manual_repeats + 1), 3))
            top_ws = Counter(grp["workspaces"]).most_common(1)[0][0] if grp["workspaces"] else snapshot.active_workspace
            patterns.append(
                DetectedPattern(
                    pattern_type="high_frequency_manual_op",
                    signature=_short_sig_hash("man", op_txt.lower()),
                    title=f"Frequent manual op ({occ}x): {op_txt[:72]}",
                    summary=f"Manual operation '{op_txt[:100]}' ran {occ} times; candidate for automation.",
                    occurrences=occ,
                    confidence=conf,
                    workspace=top_ws,
                    steps=(op_txt,),
                    evidence={"category": "manual_op", "operation": op_txt},
                )
            )

        # File-change burst detection grouped by (directory, extension)
        burst_groups: dict[tuple[str, str], dict[str, Any]] = {}
        min_burst = max(self._min_manual_repeats, 4)
        for ch in snapshot.recent_file_changes:
            raw_p = str(ch.get("path") or "").strip()
            if not raw_p or _is_ephemeral_or_sensitive_text(raw_p):
                continue
            p_obj = Path(raw_p)
            parent_dir = str(p_obj.parent)
            ext = p_obj.suffix.lower()
            key = (os.path.normcase(parent_dir), ext)
            grp = burst_groups.setdefault(
                key,
                {"directory": parent_dir, "extension": ext, "count": 0, "workspace": str(ch.get("workspace") or "")},
            )
            grp["count"] += 1
        for grp in burst_groups.values():
            occ = int(grp["count"])
            if occ < min_burst:
                continue
            dir_str = str(grp["directory"])
            ext_str = str(grp["extension"])
            label_ext = f"*{ext_str}" if ext_str else "files"
            conf = min(0.94, round(0.55 + 0.08 * (occ - min_burst + 1), 3))
            patterns.append(
                DetectedPattern(
                    pattern_type="high_frequency_manual_op",
                    signature=_short_sig_hash("burst", f"{dir_str}|{ext_str}"),
                    title=f"File burst ({occ}x {label_ext}) in {Path(dir_str).name or dir_str}",
                    summary=f"Observed {occ} {label_ext} changes in {dir_str}; candidate for a file_created automation.",
                    occurrences=occ,
                    confidence=conf,
                    workspace=str(grp["workspace"] or snapshot.active_workspace),
                    evidence={"category": "file_burst", "directory": dir_str, "extension": ext_str},
                )
            )

        # 4. Workspace drift detection
        active_key = _normalize_ws_key(snapshot.active_workspace)
        ws_counts: Counter[str] = Counter()
        ws_canon: dict[str, str] = {}
        for ev in snapshot.recent_events:
            if ev.kind not in ("window_focus", "file_change", "command"):
                continue
            ws_raw = str(ev.workspace or "").strip()
            if not ws_raw or _is_ephemeral_or_sensitive_text(ws_raw):
                continue
            ws_key = _normalize_ws_key(ws_raw)
            if not ws_key or ws_key == active_key:
                continue
            ws_counts[ws_key] += 1
            ws_canon.setdefault(ws_key, ws_raw)
        if ws_counts:
            top_key, top_occ = ws_counts.most_common(1)[0]
            if top_occ >= self._min_workspace_signals:
                target_ws = ws_canon[top_key]
                conf = min(0.95, round(0.62 + 0.09 * (top_occ - 1), 3))
                patterns.append(
                    DetectedPattern(
                        pattern_type="workspace_drift",
                        signature=_short_sig_hash("ws", top_key),
                        title=f"Sync active workspace → {Path(target_ws).name or target_ws}",
                        summary=f"Detected {top_occ} recent signal(s) in {target_ws} while active workspace is {snapshot.active_workspace or 'unset'}.",
                        occurrences=top_occ,
                        confidence=conf,
                        workspace=target_ws,
                        evidence={
                            "target_workspace": target_ws,
                            "active_workspace": snapshot.active_workspace,
                            "signal_count": top_occ,
                        },
                    )
                )

        filtered = [p for p in patterns if p.confidence >= self._min_confidence]
        filtered.sort(key=lambda p: (-p.confidence, -p.occurrences, p.signature))
        return filtered

    def detect_from_events(
        self,
        events: Sequence[WorkspaceEvent | Mapping[str, Any]],
        *,
        active_workspace: str = "",
    ) -> list[DetectedPattern]:
        monitor = ProactiveOSMonitor()
        monitor.ingest_events(events)
        snapshot = monitor.poll_workspace_signals(active_workspace=active_workspace)
        return self.detect(snapshot)

    def detect_proposals(
        self,
        snapshot: WorkspaceSnapshot,
        *,
        generator: StewardProposalGenerator | None = None,
    ) -> list[StewardProposal]:
        eff_gen = generator or StewardProposalGenerator(min_confidence=self._min_confidence)
        return eff_gen.generate(self.detect(snapshot))


class StewardProposalGenerator:
    """Converts DetectedPattern records into typed, confidence-scored StewardProposal objects."""

    def __init__(self, *, min_confidence: float = 0.55) -> None:
        self._min_confidence = max(0.0, min(1.0, float(min_confidence)))

    @property
    def min_confidence(self) -> float:
        return self._min_confidence

    def generate_one(
        self,
        pattern: DetectedPattern,
        *,
        existing_skill_signatures: frozenset[str] = frozenset(),
        existing_automation_signatures: frozenset[str] = frozenset(),
    ) -> StewardProposal | None:
        if pattern.confidence < self._min_confidence:
            return None

        if pattern.pattern_type == "repeated_command_sequence":
            if pattern.signature in existing_skill_signatures:
                return None
            raw_steps = list(pattern.steps or pattern.evidence.get("commands") or ())
            if len(raw_steps) < 2:
                return None
            seq_label = _derive_sequence_label(raw_steps)
            skill_name = f"Workflow: {seq_label}"[:80]
            actionable_steps = [f"Run command: {s}" for s in raw_steps]
            first_word = re.sub(r"[^a-z0-9_-]+", "", raw_steps[0].split()[0].lower()) if raw_steps[0].split() else "workflow"
            triggers = [f"workflow {first_word}", seq_label.lower().replace(" → ", " ")]
            return StewardProposal(
                action_type="skill_crystallization",
                title=f"Crystallize skill: {seq_label}",
                summary=pattern.summary,
                confidence=float(pattern.confidence),
                dedupe_key=f"proactive_skill:{pattern.signature}",
                pattern_type=pattern.pattern_type,
                payload={
                    "skill_name": skill_name,
                    "description": f"Auto-detected {len(raw_steps)}-step workflow ({pattern.occurrences}x).",
                    "steps": actionable_steps,
                    "triggers": triggers,
                    "playbook_signature": pattern.signature,
                    "workspace": pattern.workspace,
                    "occurrences": pattern.occurrences,
                    "confidence": float(pattern.confidence),
                },
                verified_value=min(0.95, round(0.68 + 0.25 * float(pattern.confidence), 3)),
                flow_depth=0.20,
            )

        if pattern.pattern_type == "repeated_error_signature":
            if pattern.signature in existing_automation_signatures:
                return None
            err_sig = str(pattern.evidence.get("error_signature") or pattern.title).strip()
            proc = str(pattern.evidence.get("process") or "").strip()
            if proc:
                trigger_type = "app_event"
                trigger_config: dict[str, Any] = {"pattern": proc, "cooldown_s": 120.0}
            else:
                trigger_type = "manual"
                trigger_config = {"one_click": True, "error_signature": err_sig[:120]}
            auto_name = f"Diagnose recurring error: {err_sig[:56]}"
            action_prompt = (
                f"Investigate recurring error ({pattern.occurrences}x): {err_sig}. "
                f"Check workspace {pattern.workspace or 'current'}, summarize root cause, and propose a minimal fix."
            )
            return StewardProposal(
                action_type="automation_suggestion",
                title=f"Automate fix check: {err_sig[:64]}",
                summary=pattern.summary,
                confidence=float(pattern.confidence),
                dedupe_key=f"proactive_auto:{pattern.signature}",
                pattern_type=pattern.pattern_type,
                payload={
                    "automation_name": auto_name,
                    "trigger_type": trigger_type,
                    "trigger_config": trigger_config,
                    "action_prompt": action_prompt,
                    "dedupe_signature": pattern.signature,
                    "sources": list(pattern.evidence.get("sources") or ()),
                    "workspace": pattern.workspace,
                    "occurrences": pattern.occurrences,
                    "confidence": float(pattern.confidence),
                },
                verified_value=min(0.95, round(0.70 + 0.22 * float(pattern.confidence), 3)),
                flow_depth=0.22,
            )

        if pattern.pattern_type == "high_frequency_manual_op":
            if pattern.signature in existing_automation_signatures:
                return None
            if pattern.evidence.get("category") == "file_burst":
                directory = str(pattern.evidence.get("directory") or "").strip()
                ext = str(pattern.evidence.get("extension") or "").strip()
                pat_glob = f"*{ext}" if ext else "*"
                if not directory:
                    return None
                auto_name = f"Watch {Path(directory).name or directory} ({pat_glob})"
                trigger_type = "file_created"
                trigger_config = {"path": directory, "pattern": pat_glob, "cooldown_s": 15.0}
                action_prompt = (
                    f"Handle newly created {pat_glob} files in {directory} "
                    f"(detected {pattern.occurrences}x recent activity burst)."
                )
            else:
                op_name = str(pattern.evidence.get("operation") or pattern.title).strip()
                auto_name = f"Shortcut: {op_name[:64]}"
                trigger_type = "manual"
                trigger_config = {"one_click": True, "operation": op_name[:120]}
                action_prompt = (
                    f"Execute frequent operation ({pattern.occurrences}x observed): {op_name} "
                    f"in workspace {pattern.workspace or 'current'}."
                )
            return StewardProposal(
                action_type="automation_suggestion",
                title=f"Automate: {auto_name[:72]}",
                summary=pattern.summary,
                confidence=float(pattern.confidence),
                dedupe_key=f"proactive_auto:{pattern.signature}",
                pattern_type=pattern.pattern_type,
                payload={
                    "automation_name": auto_name,
                    "trigger_type": trigger_type,
                    "trigger_config": trigger_config,
                    "action_prompt": action_prompt,
                    "dedupe_signature": pattern.signature,
                    "workspace": pattern.workspace,
                    "occurrences": pattern.occurrences,
                    "confidence": float(pattern.confidence),
                },
                verified_value=min(0.92, round(0.66 + 0.22 * float(pattern.confidence), 3)),
                flow_depth=0.25,
            )

        if pattern.pattern_type == "workspace_drift":
            target_ws = str(pattern.workspace or pattern.evidence.get("target_workspace") or "").strip()
            if not target_ws:
                return None
            return StewardProposal(
                action_type="workspace_sync",
                title=f"Sync active workspace → {Path(target_ws).name or target_ws}",
                summary=pattern.summary,
                confidence=float(pattern.confidence),
                dedupe_key=f"proactive_ws:{pattern.signature}",
                pattern_type=pattern.pattern_type,
                payload={
                    "target_workspace": target_ws,
                    "previous_workspace": str(pattern.evidence.get("active_workspace") or ""),
                    "signal_count": pattern.occurrences,
                    "confidence": float(pattern.confidence),
                },
                verified_value=min(0.95, round(0.70 + 0.24 * float(pattern.confidence), 3)),
                flow_depth=0.15,
            )

        return None

    def generate(
        self,
        patterns: Sequence[DetectedPattern],
        *,
        existing_skill_signatures: Sequence[str] = (),
        existing_automation_signatures: Sequence[str] = (),
    ) -> list[StewardProposal]:
        skill_sigs = frozenset(str(s).strip() for s in existing_skill_signatures if str(s or "").strip())
        auto_sigs = frozenset(str(s).strip() for s in existing_automation_signatures if str(s or "").strip())
        seen_keys: set[str] = set()
        out: list[StewardProposal] = []
        for pattern in patterns or ():
            prop = self.generate_one(
                pattern,
                existing_skill_signatures=skill_sigs,
                existing_automation_signatures=auto_sigs,
            )
            if prop is None or prop.dedupe_key in seen_keys:
                continue
            seen_keys.add(prop.dedupe_key)
            out.append(prop)
        out.sort(key=lambda p: (-p.confidence, p.dedupe_key))
        return out


class StewardEngine:
    """Unprompted System & Human Stewardship daemon powered by the isolated NVIDIA Key-2 subconscious lane."""

    def __init__(
        self,
        *,
        state_path: Path | str = Path("data/steward_state.json"),
        quarantine_dir: Path | str = Path("data/steward_quarantine"),
        downloads_dir: Path | str | None = None,
        bus: Any = None,
        state: Any = None,
        brain: Any = None,
        memory_store: Any = None,
        recall_engine: Any = None,
        experience_engine: Any = None,
        checkpoint_manager: Any = None,
        indexer: Any = None,
        foresight_engine: Any = None,
        compute_governor: Any = None,
        user_twin: Any = None,
        skill_manager: Any = None,
        automation_engine: Any = None,
        app_studio: Any = None,
        diagnostic_synapse: StewardMiniAppsSynapse | None = None,
        enabled: bool = True,
        cadence_s: float = 300.0,
        max_rpm: int = 12,
        daily_call_cap: int = 240,
        auto_quarantine_temp: bool = False,
        auto_reap_orphans: bool = False,
        auto_sync_workspace: bool = True,
        auto_triage_downloads: bool = False,
        dev_port_medic_enabled: bool = True,
        dev_log_tailer_enabled: bool = True,
        dev_log_tailer: DevLogTracebackTailerSense | None = None,
        dev_log_paths: Sequence[Path | str] | None = None,
        dev_wingman_enabled: bool = True,
        dev_wingman_detector: dev_wingman.DevWingmanDetector | None = None,
        ghost_shift_enabled: bool = True,
        auto_apply_verified_patches: bool = False,
        speculative_solver_enabled: bool = True,
        speculative_solver_cooldown_s: float = 180.0,
        visual_struggle_enabled: bool = True,
        visual_cooldown_s: float = 600.0,
        dirty_checkpoint_idle_s: float = 900.0,
        handover_min_idle_s: float = 1800.0,
        stale_temp_age_hours: float = 48.0,
        ronova_flavor_enabled: bool = True,
        ronova_drama_level: str = "auto",
        auto_prune_memories: bool = False,
        stale_memory_age_days: float = 30.0,
        prune_memory_max_importance: int = 3,
        proactive_os_enabled: bool = True,
        proactive_interval_s: float = 300.0,
        proactive_min_confidence: float = 0.55,
        auto_sync_proactive_workspace: bool = False,
        proactive_monitor: ProactiveOSMonitor | None = None,
        pattern_detector: PatternDetector | None = None,
        proposal_generator: StewardProposalGenerator | None = None,
        known_workspaces: Sequence[Path | str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        now_dt_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        process_scanner: Callable[[], list[dict[str, Any]]] | None = None,
        process_killer: Callable[[int, str], tuple[bool, str]] | None = None,
        port_scanner: Callable[[], list[dict[str, Any]]] | None = None,
        file_opener: Callable[[Path], tuple[bool, str]] | None = None,
        app_launcher: Callable[[str, Sequence[str]], tuple[bool, int | None, str]] | None = None,
        screen_capturer: Callable[[], Any] | None = None,
        screen_ocr_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._state_path = Path(state_path)
        self._quarantine_dir = Path(quarantine_dir)
        self._downloads_dir = Path(downloads_dir) if downloads_dir is not None else (Path.home() / "Downloads")
        self._bus = bus
        self._state = state
        self._brain = brain
        self._memory_store = memory_store
        self._recall_engine = recall_engine
        self._experience_engine = experience_engine
        self._checkpoint_manager = checkpoint_manager
        self._indexer = indexer
        self._foresight_engine = foresight_engine
        self._compute_governor = compute_governor
        self._user_twin = user_twin
        self._skill_manager = skill_manager
        self._automation_engine = automation_engine
        self._app_studio = app_studio
        self._diagnostic_synapse = diagnostic_synapse
        self._som_rescue_synapse: Any = None
        self._dev_log_tailer = dev_log_tailer or DevLogTracebackTailerSense(clock=clock)
        self._dev_wingman = dev_wingman_detector or dev_wingman.DevWingmanDetector(clock=clock)
        self._dev_log_paths: list[Path] | None = (
            [Path(p) for p in dev_log_paths] if dev_log_paths is not None else None
        )

        self._clock = clock
        self._now_dt_provider = now_dt_provider
        self._process_scanner = process_scanner or default_process_scanner
        self._process_killer = process_killer or default_process_killer
        self._port_scanner = port_scanner or default_dev_port_scanner
        self._file_opener = file_opener or default_file_opener
        self._app_launcher = app_launcher or default_app_launcher
        self._opened_files: list[str] = []
        self._last_opened_file: str = ""
        self._screen_capturer = screen_capturer or _default_screen_capturer
        self._screen_ocr_fn = screen_ocr_fn
        self._explicit_workspaces: list[Path] | None = (
            [Path(p).resolve(strict=False) for p in known_workspaces] if known_workspaces is not None else None
        )
        self._discovered_workspaces_cache: tuple[float, list[Path]] = (0.0, [])
        self._last_workspace_sync_mono: float = -1e9
        self._last_twin_distill_mono: float = -1e9
        self._last_proactive_tick_mono: float = -1e9

        self._config: dict[str, Any] = {
            "enabled": bool(enabled),
            "cadence_s": max(30.0, float(cadence_s)),
            "max_rpm": max(1, int(max_rpm)),
            "daily_call_cap": max(1, int(daily_call_cap)),
            "auto_quarantine_temp": bool(auto_quarantine_temp),
            "auto_reap_orphans": bool(auto_reap_orphans),
            "auto_sync_workspace": bool(auto_sync_workspace),
            "auto_triage_downloads": bool(auto_triage_downloads),
            "dev_port_medic_enabled": bool(dev_port_medic_enabled),
            "dev_log_tailer_enabled": bool(dev_log_tailer_enabled),
            "dev_wingman_enabled": bool(dev_wingman_enabled),
            "ghost_shift_enabled": bool(ghost_shift_enabled),
            "auto_apply_verified_patches": bool(auto_apply_verified_patches),
            "speculative_solver_enabled": bool(speculative_solver_enabled),
            "speculative_solver_cooldown_s": max(10.0, float(speculative_solver_cooldown_s)),
            "visual_struggle_enabled": bool(visual_struggle_enabled),
            "visual_cooldown_s": max(30.0, float(visual_cooldown_s)),
            "dirty_checkpoint_idle_s": max(60.0, float(dirty_checkpoint_idle_s)),
            "handover_min_idle_s": max(60.0, float(handover_min_idle_s)),
            "stale_temp_age_hours": max(24.0, float(stale_temp_age_hours)),
            "ronova_flavor_enabled": bool(ronova_flavor_enabled),
            "ronova_drama_level": _normalize_ronova_drama_level(ronova_drama_level, allow_auto=True),
            "auto_prune_memories": bool(auto_prune_memories),
            "stale_memory_age_days": max(1.0, float(stale_memory_age_days)),
            "prune_memory_max_importance": max(1, min(10, int(prune_memory_max_importance))),
            "proactive_os_enabled": bool(proactive_os_enabled),
            "proactive_interval_s": max(10.0, float(proactive_interval_s)),
            "proactive_min_confidence": max(0.0, min(1.0, float(proactive_min_confidence))),
            "auto_sync_proactive_workspace": bool(auto_sync_proactive_workspace),
        }
        today = self._today_str()
        self._thresholds: dict[str, float] = {}
        self._proposals: list[dict[str, Any]] = []
        self._ledger: list[dict[str, Any]] = []
        self._handover: dict[str, Any] | None = None
        self._stats: dict[str, Any] = _default_stats(today)
        self._dirty_fingerprints: dict[str, str] = {}
        self._speculative_fingerprints: dict[str, str] = {}
        self._indexed_downloads: dict[str, float] = {}
        self._current_regime: str = "other"

        self._rpm_window: deque[float] = deque()
        self._error_events: deque[tuple[float, str]] = deque()
        self._last_regime_change_mono: float = 0.0
        self._last_idle_ghost_mono: float = 0.0
        self._last_visual_capture_mono: float = -1e9
        self._last_speculative_solve_mono: float = -1e9
        self._last_window_title: str = ""
        self._last_process_name: str = ""
        self._last_url: str = ""
        self._running_sweep = False
        self._lock = threading.RLock()
        self._unsubs: list[Callable[[], None]] = []
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

        eff_indexer = self._resolve(self._indexer, "indexer", "knowledge_indexer")
        self._proactive_monitor: ProactiveOSMonitor = proactive_monitor or ProactiveOSMonitor(
            indexer=eff_indexer,
            state=self._state,
            bus=self._bus,
            clock=self._clock,
            now_dt_provider=self._now_dt_provider,
            known_workspaces_provider=self._discover_known_workspaces,
        )
        self._pattern_detector: PatternDetector = pattern_detector or PatternDetector(
            min_confidence=min(0.50, float(self._config["proactive_min_confidence"])),
        )
        self._proposal_generator: StewardProposalGenerator = proposal_generator or StewardProposalGenerator(
            min_confidence=float(self._config["proactive_min_confidence"]),
        )

        self._load()

    @property
    def proactive_monitor(self) -> ProactiveOSMonitor:
        return self._proactive_monitor

    @property
    def pattern_detector(self) -> PatternDetector:
        return self._pattern_detector

    @property
    def proposal_generator(self) -> StewardProposalGenerator:
        return self._proposal_generator

    def _today_str(self) -> str:
        return self._now_dt_provider().astimezone(timezone.utc).strftime("%Y-%m-%d")

    def _now_iso(self) -> str:
        return self._now_dt_provider().astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _roll_daily_stats_locked(self) -> None:
        today = self._today_str()
        if str(self._stats.get("subconscious_date") or "") != today:
            self._stats["subconscious_date"] = today
            self._stats["subconscious_calls_today"] = 0

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return
            if isinstance(raw.get("config"), Mapping):
                for k, v in raw["config"].items():
                    if k in self._config:
                        self._config[k] = v
                self._config["cadence_s"] = max(30.0, float(self._config["cadence_s"]))
                self._config["max_rpm"] = max(1, int(self._config["max_rpm"]))
                self._config["daily_call_cap"] = max(1, int(self._config["daily_call_cap"]))
                self._config["stale_temp_age_hours"] = max(24.0, float(self._config["stale_temp_age_hours"]))
                self._config["ronova_flavor_enabled"] = bool(self._config.get("ronova_flavor_enabled", True))
                self._config["ronova_drama_level"] = _normalize_ronova_drama_level(
                    str(self._config.get("ronova_drama_level") or "auto"),
                    allow_auto=True,
                )
                self._config["auto_prune_memories"] = bool(self._config.get("auto_prune_memories", False))
                self._config["stale_memory_age_days"] = max(1.0, float(self._config.get("stale_memory_age_days", 30.0)))
                self._config["prune_memory_max_importance"] = max(
                    1, min(10, int(self._config.get("prune_memory_max_importance", 3)))
                )
                self._config["speculative_solver_cooldown_s"] = max(
                    10.0, float(self._config.get("speculative_solver_cooldown_s", 180.0))
                )
                self._config["proactive_interval_s"] = max(
                    10.0, float(self._config.get("proactive_interval_s", 300.0))
                )
                self._config["proactive_min_confidence"] = max(
                    0.0, min(1.0, float(self._config.get("proactive_min_confidence", 0.55)))
                )
            if isinstance(raw.get("thresholds"), Mapping):
                self._thresholds = {
                    str(k): max(MIN_THRESHOLD, min(MAX_THRESHOLD, float(v)))
                    for k, v in raw["thresholds"].items()
                }
            if isinstance(raw.get("proposals"), list):
                self._proposals = [dict(p) for p in raw["proposals"] if isinstance(p, Mapping)][-MAX_PROPOSALS:]
            if isinstance(raw.get("ledger"), list):
                self._ledger = [dict(a) for a in raw["ledger"] if isinstance(a, Mapping)][-MAX_LEDGER_ITEMS:]
            if isinstance(raw.get("handover"), Mapping):
                self._handover = dict(raw["handover"])
            if isinstance(raw.get("stats"), Mapping):
                base = _default_stats(self._today_str())
                for k in base:
                    if k in raw["stats"]:
                        base[k] = raw["stats"][k]
                self._stats = base
            if isinstance(raw.get("dirty_fingerprints"), Mapping):
                self._dirty_fingerprints = {str(k): str(v) for k, v in raw["dirty_fingerprints"].items()}
            if isinstance(raw.get("speculative_fingerprints"), Mapping):
                items = list(raw["speculative_fingerprints"].items())[-100:]
                self._speculative_fingerprints = {str(k): str(v) for k, v in items}
            if isinstance(raw.get("indexed_downloads"), Mapping):
                self._indexed_downloads = {str(k): float(v) for k, v in raw["indexed_downloads"].items()}
            if raw.get("current_regime"):
                self._current_regime = str(raw["current_regime"])
            self._roll_daily_stats_locked()
        except Exception:
            logger.warning("Failed loading Steward state from %s", self._state_path, exc_info=True)

    def _persist(self) -> None:
        with self._lock:
            self._roll_daily_stats_locked()
            payload = {
                "config": dict(self._config),
                "thresholds": dict(self._thresholds),
                "proposals": self._proposals[-MAX_PROPOSALS:],
                "ledger": self._ledger[-MAX_LEDGER_ITEMS:],
                "handover": dict(self._handover) if isinstance(self._handover, Mapping) else None,
                "stats": dict(self._stats),
                "dirty_fingerprints": dict(self._dirty_fingerprints),
                "speculative_fingerprints": dict(self._speculative_fingerprints),
                "indexed_downloads": dict(self._indexed_downloads),
                "current_regime": self._current_regime,
            }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting Steward state", exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="steward", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def _resolve(self, direct: Any, *state_attrs: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            for attr in state_attrs:
                cand = getattr(self._state, attr, None)
                if cand is not None:
                    return cand
        return None

    def _default_workspace_path(self, explicit: str | Path | None = None) -> Path:
        raw = str(
            explicit
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if raw:
            return Path(raw).resolve(strict=False)
        return Path.cwd().resolve(strict=False)

    def _build_ronova_flavor(
        self,
        *,
        kind: str,
        title: str,
        summary: str,
        ring: int = 0,
        undoable: bool = False,
        ronova_context: Mapping[str, Any] | None = None,
        ronova_flavor: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not bool(self._config.get("ronova_flavor_enabled", True)):
            return None
        if ronova_flavor is not None:
            return dict(ronova_flavor)
        ctx = dict(ronova_context or {})
        cfg_level = _normalize_ronova_drama_level(str(self._config.get("ronova_drama_level") or "auto"), allow_auto=True)
        drama_ov = str(ctx.get("drama_override") or ("" if cfg_level == "auto" else cfg_level))
        return format_ronova_action_flavor(
            kind,
            base_title=title,
            base_summary=summary,
            ring=ring,
            count=int(ctx.get("count", 1)),
            bytes_reclaimed=int(ctx.get("bytes_reclaimed", 0)),
            ram_percent=float(ctx.get("ram_percent", 0.0)),
            vagus_regime=str(ctx.get("vagus_regime") or self.current_vagus_regime()),
            error_streak=int(ctx.get("error_streak", self.recent_error_streak())),
            target_label=str(ctx.get("target_label") or ""),
            undoable=bool(ctx.get("undoable", undoable)),
            seed=str(ctx.get("seed") or title),
            drama_override=drama_ov,
        )

    def _record_ledger(
        self,
        *,
        ring: int,
        kind: str,
        title: str,
        summary: str,
        undoable: bool = False,
        metadata: Mapping[str, Any] | None = None,
        ronova_context: Mapping[str, Any] | None = None,
        ronova_flavor: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = dict(metadata or {})
        flavor = self._build_ronova_flavor(
            kind=kind,
            title=title,
            summary=summary,
            ring=ring,
            undoable=undoable,
            ronova_context=ronova_context,
            ronova_flavor=ronova_flavor,
        )
        eff_title = str(flavor["title"] if flavor else title)[:140]
        eff_summary = str(flavor["summary"] if flavor else summary)[:320]
        if flavor is not None:
            meta["ronova"] = dict(flavor)
        item: dict[str, Any] = {
            "id": f"act_{uuid.uuid4().hex[:8]}",
            "ts": self._now_iso(),
            "ring": int(ring),
            "kind": str(kind),
            "title": eff_title,
            "summary": eff_summary,
            "undoable": bool(undoable),
            "undone": False,
            "metadata": meta,
        }
        if flavor is not None:
            item["shade"] = "ronova"
            item["drama_tier"] = str(flavor["drama_tier"])
            item["flavor_text"] = str(flavor["justification"])
            item["machiavellian_reasoning"] = str(flavor["machiavellian_reasoning"])
            item["undo_dialog"] = str(flavor["undo_dialog"])
        with self._lock:
            self._ledger.append(item)
            self._ledger = self._ledger[-MAX_LEDGER_ITEMS:]
        self._persist()
        self._emit("steward.action.handled", item)
        return item

    def _stage_proposal(
        self,
        *,
        kind: str,
        dedupe_key: str,
        title: str,
        summary: str,
        payload: Mapping[str, Any] | None = None,
        verified_value: float = 0.72,
        flow_depth: float = 0.25,
        ronova_context: Mapping[str, Any] | None = None,
        ronova_flavor: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Stage a deduplicated Ring-1 proposal and return (proposal, created_new)."""
        prop_payload = dict(payload or {})
        flavor = self._build_ronova_flavor(
            kind=kind,
            title=title,
            summary=summary,
            ring=1,
            undoable=bool((ronova_context or {}).get("undoable", kind in ("quarantine_clutter", "triage_downloads", "apply_shadow_patch", "prune_memories"))),
            ronova_context=ronova_context,
            ronova_flavor=ronova_flavor,
        )
        eff_title = str(flavor["title"] if flavor else title)[:140]
        eff_summary = str(flavor["summary"] if flavor else summary)[:360]
        if flavor is not None:
            prop_payload["ronova"] = dict(flavor)
        with self._lock:
            for existing in self._proposals:
                if existing.get("status") == "pending" and existing.get("dedupe_key") == dedupe_key:
                    existing["title"] = eff_title
                    existing["summary"] = eff_summary
                    existing["payload"] = dict(prop_payload)
                    existing["updated_at"] = self._now_iso()
                    if flavor is not None:
                        existing["shade"] = "ronova"
                        existing["drama_tier"] = str(flavor["drama_tier"])
                        existing["flavor_text"] = str(flavor["justification"])
                        existing["machiavellian_reasoning"] = str(flavor["machiavellian_reasoning"])
                        existing["undo_dialog"] = str(flavor["undo_dialog"])
                    self._persist()
                    return dict(existing), False
        gate = self.evaluate_interruption(kind, verified_value=verified_value, flow_depth=flow_depth)
        prop: dict[str, Any] = {
            "id": f"prop_{uuid.uuid4().hex[:8]}",
            "ts": self._now_iso(),
            "updated_at": self._now_iso(),
            "kind": str(kind),
            "dedupe_key": str(dedupe_key),
            "status": "pending",
            "title": eff_title,
            "summary": eff_summary,
            "evi": gate["evi"],
            "threshold": gate["threshold"],
            "notify": gate["notify"],
            "payload": prop_payload,
        }
        if flavor is not None:
            prop["shade"] = "ronova"
            prop["drama_tier"] = str(flavor["drama_tier"])
            prop["flavor_text"] = str(flavor["justification"])
            prop["machiavellian_reasoning"] = str(flavor["machiavellian_reasoning"])
            prop["undo_dialog"] = str(flavor["undo_dialog"])
        with self._lock:
            self._proposals.append(prop)
            self._proposals = self._proposals[-MAX_PROPOSALS:]
        self._persist()
        self._emit("steward.proposal.created", prop)
        return prop, True

    def _get_diagnostic_synapse(self) -> StewardMiniAppsSynapse:
        if self._diagnostic_synapse is None:
            self._diagnostic_synapse = StewardMiniAppsSynapse(
                app_studio=self._resolve(self._app_studio, "app_studio"),
                clock=self._clock,
                drama_tier_resolver=resolve_ronova_drama_tier,
            )
        return self._diagnostic_synapse

    def _bridge_diagnostic_miniapp(
        self, *, friction_kind: str, target_key: str, title: str, summary: str,
        proposal: dict[str, Any] | None = None, pid: int = 0, port: int = 0,
        process_name: str = "", ram_percent: float = 0.0,
        metadata: Mapping[str, Any] | None = None, force: bool = False,
    ) -> dict[str, Any] | None:
        try:
            syn = self._get_diagnostic_synapse()
            cfg_lvl = _normalize_ronova_drama_level(str(self._config.get("ronova_drama_level") or "auto"), allow_auto=True)
            prop_id = str((proposal or {}).get("id") or "")
            res = syn.record_and_maybe_spawn(
                friction_kind=friction_kind, target_key=target_key, title=title, summary=summary,
                proposal_id=prop_id, pid=pid, port=port, process_name=process_name, ram_percent=ram_percent,
                vagus_regime=self.current_vagus_regime(), error_streak=self.recent_error_streak(),
                drama_override="" if cfg_lvl == "auto" else cfg_lvl, metadata=metadata, force=force,
            )
            if not res.get("spawned"):
                return res
            diag_ref = syn.build_proposal_attachment(res)
            if isinstance(proposal, dict):
                proposal.setdefault("payload", {})["diagnostic_miniapp"] = diag_ref
                proposal["diagnostic_miniapp_url"] = diag_ref["url"]
            with self._lock:
                if prop_id:
                    for ex in self._proposals:
                        if ex.get("id") == prop_id:
                            ex.setdefault("payload", {})["diagnostic_miniapp"] = diag_ref
                            ex["diagnostic_miniapp_url"] = diag_ref["url"]
                            break
                self._stats["diagnostic_miniapps_spawned"] = int(self._stats.get("diagnostic_miniapps_spawned", 0)) + 1
            self._persist()
            self._emit("steward.diagnostic_miniapp.spawned", {**diag_ref, "proposal_id": prop_id, "title": title, "friction_kind": friction_kind, "target_key": target_key})
            return res
        except Exception:
            logger.debug("Steward diagnostic Mini-App bridge failed", exc_info=True)
            return None

    def _handle_friction_diagnostic_event(self, ev: Event) -> dict[str, Any] | None:
        if not bool(self._config.get("enabled", True)):
            return None
        params = self._get_diagnostic_synapse().parse_friction_event(str(ev.topic or ""), ev.payload if isinstance(ev.payload, Mapping) else {})
        return self._bridge_diagnostic_miniapp(**params)

    # ------------------------------------------------------------------
    # Lifecycle & EventBus wiring
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._bus is not None and hasattr(self._bus, "subscribe") and not self._unsubs:
            self._unsubs = [
                self._bus.subscribe("sense.system.high_load", self._handle_high_load_event, priority=Priority.LOW, name="steward.high_load"),
                self._bus.subscribe("sense.idle.threshold", self._handle_idle_threshold_event, priority=Priority.LOW, name="steward.idle"),
                self._bus.subscribe("sense.idle.resumed", self._handle_idle_resumed_event, priority=Priority.LOW, name="steward.resumed"),
                self._bus.subscribe("sense.window.changed", self._handle_window_changed_event, priority=Priority.LOW, name="steward.window"),
                self._bus.subscribe("sense.work.debug_spiral", self._handle_debug_spiral_event, priority=Priority.LOW, name="steward.debug_spiral"),
                self._bus.subscribe("tool.error", self._handle_error_event, priority=Priority.LOW, name="steward.tool_err"),
                self._bus.subscribe("chat.turn.error", self._handle_error_event, priority=Priority.LOW, name="steward.chat_err"),
                self._bus.subscribe("indexer.progress", self._handle_indexer_progress_event, priority=Priority.LOW, name="steward.indexer_progress"),
                self._bus.subscribe("chat.tool_trace", self._handle_tool_trace_event, priority=Priority.LOW, name="steward.tool_trace"),
                self._bus.subscribe("steward.friction.detected", self._handle_friction_diagnostic_event, priority=Priority.LOW, name="steward.friction_diag"),
                self._bus.subscribe("steward.process.reaped", self._handle_friction_diagnostic_event, priority=Priority.LOW, name="steward.reaped_diag"),
                self._bus.subscribe("steward.dev_port.collision", self._handle_friction_diagnostic_event, priority=Priority.LOW, name="steward.port_diag"),
                self._bus.subscribe("steward.visual.diagnosis", self._handle_friction_diagnostic_event, priority=Priority.LOW, name="steward.visual_diag"),
                self._bus.subscribe("sense.clipboard.classified", self._handle_wingman_clipboard_event, priority=Priority.LOW, name="steward.wingman_clipboard"),
                self._bus.subscribe("sense.git.velocity_thrash", self._handle_wingman_velocity_event, priority=Priority.LOW, name="steward.wingman_velocity"),
            ]
        self._stop_event.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._daemon_loop(), name="steward:subconscious_daemon")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._task = None

    async def _daemon_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cadence = max(30.0, float(self._config.get("cadence_s", 300.0)))
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=cadence)
                except TimeoutError:
                    pass
                if self._stop_event.is_set():
                    break
                if bool(self._config.get("enabled", True)):
                    await self.run_sweep(kind="all")
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Steward daemon tick error", exc_info=True)

    async def _handle_high_load_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        await self.inspect_system_pressure(ev.payload if isinstance(ev.payload, Mapping) else None)

    async def _handle_idle_threshold_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        idle_s = float(p.get("idle_s") or p.get("seconds") or p.get("threshold_s") or 0.0)
        await self.run_dirty_repo_insurance(idle_s=idle_s)
        if bool(self._config.get("ghost_shift_enabled", True)) and idle_s >= float(
            self._config.get("dirty_checkpoint_idle_s", 900.0)
        ):
            now_m = self._clock()
            if (now_m - self._last_idle_ghost_mono) >= 1800.0:
                self._last_idle_ghost_mono = now_m
                await self.run_ghost_shift(trigger="idle")

    async def _handle_idle_resumed_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        idle_s = float(p.get("idle_s") or p.get("idle_duration_s") or p.get("duration_s") or 0.0)
        await self.on_user_resumed(idle_s)

    def _handle_window_changed_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        self.on_window_changed(ev.payload if isinstance(ev.payload, Mapping) else {})

    async def _handle_error_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        await self.on_struggle_signal(ev.payload if isinstance(ev.payload, Mapping) else {})

    async def _handle_debug_spiral_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        await self.on_debug_spiral_event(ev.payload if isinstance(ev.payload, Mapping) else {})

    def _handle_wingman_clipboard_event(self, ev: Event) -> None:
        if bool(self._config.get("enabled", True)) and isinstance(ev.payload, Mapping):
            self._dev_wingman.record_clipboard_signal(ev.payload)

    def _handle_wingman_velocity_event(self, ev: Event) -> None:
        if bool(self._config.get("enabled", True)) and isinstance(ev.payload, Mapping):
            self._dev_wingman.record_git_velocity(ev.payload)

    def _handle_indexer_progress_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        status = str(p.get("status") or "").strip().lower()
        if status not in ("indexed", "removed", "completed"):
            return
        fp = str(p.get("file_path") or "").strip()
        root = str(p.get("root_path") or "").strip()
        if fp:
            self._proactive_monitor.record_file_change(fp, workspace=root, action=status, source="indexer")
        elif status == "completed" and int(p.get("files_indexed") or 0) > 0 and root:
            self._proactive_monitor.record_file_change(
                root,
                workspace=root,
                action="root_indexed",
                source="indexer",
                metadata={"files_indexed": int(p.get("files_indexed") or 0)},
            )

    def _handle_tool_trace_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        t_name = str(p.get("tool") or p.get("tool_name") or p.get("name") or "").strip()
        if not t_name:
            return
        ws = str(p.get("workspace_path") or p.get("workspace") or "").strip()
        if p.get("ok") is False or p.get("error"):
            err_msg = str(p.get("error") or p.get("summary") or t_name).strip()
            self._proactive_monitor.record_error(err_msg, source="tool", workspace=ws)
        else:
            self._proactive_monitor.record_command(t_name, workspace=ws, source="tool_trace")

    def recent_error_streak(self) -> int:
        now_m = self._clock()
        with self._lock:
            while self._error_events and (now_m - self._error_events[0][0]) > 1200.0:
                self._error_events.popleft()
            return len(self._error_events)

    def current_vagus_regime(self) -> str:
        st = self._state
        aff = getattr(st, "affect_engine", None) if st is not None else None
        late = _is_late_night(self._now_dt_provider())
        errs = self.recent_error_streak()
        frust = bool(getattr(st, "frustration_active", False)) if st is not None else False
        if aff is not None and hasattr(aff, "compute_vagus_modulation"):
            try:
                return str(
                    aff.compute_vagus_modulation(
                        struggle=0.65 if errs >= 3 else 0.0,
                        late_night=late,
                        error_streak=errs,
                        frustration_active=frust,
                    ).regime
                )
            except Exception:
                pass
        if late and (errs >= 2 or frust):
            return "night_guardian"
        if frust or errs >= 3:
            return "surgical_precision"
        return "baseline"

    # ------------------------------------------------------------------
    # Anti-Clippy Interruption Economics
    # ------------------------------------------------------------------

    def evaluate_interruption(
        self,
        kind: str,
        *,
        verified_value: float,
        flow_depth: float = 0.3,
    ) -> dict[str, Any]:
        k = str(kind or "generic").strip()
        with self._lock:
            tau = float(self._thresholds.get(k, DEFAULT_THRESHOLD))
        evi = round(float(verified_value) - 0.55 * float(flow_depth), 4)
        return {
            "notify": evi > tau,
            "evi": evi,
            "threshold": round(tau, 4),
            "kind": k,
        }

    def record_proposal_feedback(self, proposal_id: str, *, accepted: bool) -> dict[str, Any]:
        with self._lock:
            target = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if target is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            kind = str(target.get("kind") or "generic")
            cur_tau = float(self._thresholds.get(kind, DEFAULT_THRESHOLD))
            if accepted:
                next_tau = max(0.25, round(cur_tau - 0.05, 4))
            else:
                next_tau = min(MAX_THRESHOLD, round(cur_tau + 0.10, 4))
            self._thresholds[kind] = next_tau
        self._persist()
        twin = self._resolve(self._user_twin, "user_twin")
        if twin is not None and hasattr(twin, "observe_steward_feedback"):
            try:
                twin.observe_steward_feedback(kind, accepted=bool(accepted))
            except Exception:
                logger.debug("UserTwin steward feedback observation failed", exc_info=True)
        return {"ok": True, "kind": kind, "threshold": next_tau, "previous": cur_tau}

    # ------------------------------------------------------------------
    # Isolated NVIDIA Key-2 Subconscious LLM Lane
    # ------------------------------------------------------------------

    def _current_privacy_context(self) -> tuple[bool, str]:
        st = self._state
        title = str(self._last_window_title or (getattr(st, "active_window_title", "") if st is not None else "") or "")
        proc = str(self._last_process_name or (getattr(st, "active_process", "") if st is not None else "") or "")
        url = str(self._last_url or (getattr(st, "active_url", "") if st is not None else "") or "")
        fullscreen = bool(getattr(st, "fullscreen_active", False)) if st is not None else False
        privacy_mode = bool(getattr(st, "privacy_mode", False)) if st is not None else False
        return check_privacy_blackout(
            window_title=title,
            process_name=proc,
            active_url=url,
            fullscreen_active=fullscreen,
            privacy_mode=privacy_mode,
        )

    async def _call_subconscious_llm(
        self,
        prompt: str,
        *,
        deep: bool = False,
        max_tokens: int = 320,
        image_b64: str | None = None,
    ) -> dict[str, Any]:
        blocked, reason = self._current_privacy_context()
        if blocked:
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": f"privacy_blackout:{reason}"}

        brain = self._resolve(self._brain, "brain")
        if brain is None or not hasattr(brain, "respond"):
            return {"ok": False, "skipped": True, "reason": "no_brain"}

        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is not None and str(getattr(gov, "mode", "") or "").lower() == "survival_offline":
            return {"ok": False, "skipped": True, "reason": "survival_offline"}

        now_m = self._clock()
        with self._lock:
            self._roll_daily_stats_locked()
            if int(self._stats.get("subconscious_calls_today", 0)) >= int(self._config.get("daily_call_cap", 240)):
                return {"ok": False, "skipped": True, "reason": "daily_call_cap_reached"}
            while self._rpm_window and (now_m - self._rpm_window[0]) >= 60.0:
                self._rpm_window.popleft()
            if len(self._rpm_window) >= int(self._config.get("max_rpm", 12)):
                return {"ok": False, "skipped": True, "reason": "rpm_limit_reached"}

        nv_key_count = 0
        if hasattr(brain, "_resolve_provider_api_keys"):
            try:
                nv_key_count = len(brain._resolve_provider_api_keys("nvidia"))
            except Exception:
                nv_key_count = 0
        if bool(getattr(brain, "is_foreground_busy", False)) and nv_key_count < 2:
            with self._lock:
                self._stats["foreground_yields"] = int(self._stats.get("foreground_yields", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": "foreground_busy_single_key"}

        primary_prov = str(getattr(getattr(brain, "config", None), "primary_provider", "") or "").strip().lower()
        use_deep = bool(deep or image_b64)
        model_ov = None
        if primary_prov == "nvidia":
            model_ov = None if use_deep else STEWARD_LIGHTNING_MODEL

        from core.brain import BrainContext

        ctx = BrainContext(
            surface="bubble",
            key_lane="steward",
            isolate_from_kiri_persona=True,
            model_override=model_ov,
            effort_override="high" if (deep and not image_b64) else "none",
        )
        with self._lock:
            self._rpm_window.append(now_m)
            self._stats["subconscious_calls_today"] = int(self._stats.get("subconscious_calls_today", 0)) + 1
        self._persist()
        try:
            resp = await brain.respond(
                prompt,
                context=ctx,
                mode="tutor" if use_deep else "banter",
                image_b64=image_b64,
                max_tokens_override=max_tokens,
                include_history=False,
            )
            return {
                "ok": True,
                "text": str(getattr(resp, "bubble", "") or "").strip(),
                "provider": str(getattr(resp, "provider", "") or ""),
                "model": str(getattr(resp, "model", "") or ""),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}

    # ------------------------------------------------------------------
    # Ring-0 / Ring-1 Autonomous Stewardship Behaviors
    # ------------------------------------------------------------------

    async def run_dirty_repo_insurance(
        self,
        workspace_path: str | Path | None = None,
        *,
        force: bool = False,
        idle_s: float = 0.0,
    ) -> dict[str, Any]:
        ws = self._default_workspace_path(workspace_path)
        cp_mgr = self._resolve(self._checkpoint_manager, "checkpoint_manager")
        if cp_mgr is None or not hasattr(cp_mgr, "create_checkpoint"):
            return {"ok": True, "skipped": True, "reason": "no_checkpoint_manager"}

        is_git, dirty_files, porcelain, _diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        if not is_git or not dirty_files:
            return {"ok": True, "skipped": True, "reason": "clean_or_not_git"}

        now_dt = self._now_dt_provider()
        idle_gate = float(self._config.get("dirty_checkpoint_idle_s", 900.0))
        if not force and idle_s < idle_gate and not _is_late_night(now_dt):
            return {"ok": True, "skipped": True, "reason": "below_idle_threshold"}

        fp = hashlib.sha256(porcelain.encode("utf-8", errors="replace")).hexdigest()[:24]
        ws_key = str(ws)
        with self._lock:
            if not force and self._dirty_fingerprints.get(ws_key) == fp:
                return {"ok": True, "skipped": True, "reason": "unchanged_dirty_fingerprint"}

        existing_files = [f for f in dirty_files if (ws / f).is_file()]
        if not existing_files:
            return {"ok": True, "skipped": True, "reason": "no_existing_dirty_files"}

        label = f"Steward crash-insurance ({len(existing_files)} dirty file(s))"
        res = await asyncio.to_thread(
            cp_mgr.create_checkpoint,
            ws,
            label,
            files=existing_files,
            source="steward",
        )
        if not isinstance(res, Mapping) or not res.get("ok"):
            return {"ok": False, "error": str((res or {}).get("error") or "checkpoint_failed")}

        with self._lock:
            self._dirty_fingerprints[ws_key] = fp
            self._stats["checkpoints_created"] = int(self._stats.get("checkpoints_created", 0)) + 1
        cp_info = res.get("checkpoint") if isinstance(res.get("checkpoint"), Mapping) else res
        cp_id = str(cp_info.get("id") or cp_info.get("checkpoint_id") or "")
        entry = self._record_ledger(
            ring=0,
            kind="dirty_repo_checkpoint",
            title=f"Checkpointed {len(existing_files)} uncommitted file(s)",
            summary=f"Saved crash-insurance snapshot `{cp_id}` in {ws.name} without touching git HEAD or index.",
            undoable=False,
            metadata={"workspace": ws_key, "checkpoint_id": cp_id, "files": existing_files[:20]},
            ronova_context={"count": len(existing_files), "target_label": ws.name},
        )
        return {"ok": True, "checkpoint_id": cp_id, "files": existing_files, "ledger_entry": entry}

    def _quarantine_files(self, file_paths: Sequence[Path], *, reason: str) -> dict[str, Any]:
        batch_id = f"q_{uuid.uuid4().hex[:8]}"
        batch_dir = self._quarantine_dir / batch_id
        moved: list[dict[str, Any]] = []
        total_bytes = 0
        for src in file_paths:
            if not src.is_file() or src.is_symlink():
                continue
            try:
                sz = int(src.stat().st_size)
                batch_dir.mkdir(parents=True, exist_ok=True)
                dest_name = f"{len(moved):03d}_{src.name}"
                dest = batch_dir / dest_name
                shutil.move(str(src), str(dest))
                moved.append(
                    {
                        "original_path": str(src),
                        "quarantined_path": str(dest),
                        "name": src.name,
                        "size_bytes": sz,
                    }
                )
                total_bytes += sz
            except Exception as exc:
                logger.debug("Failed quarantining %s: %s", src, exc)
        if not moved:
            return {"ok": False, "error": "no_files_moved"}
        manifest = {
            "batch_id": batch_id,
            "created_at": self._now_iso(),
            "reason": reason,
            "items": moved,
            "total_bytes": total_bytes,
            "undone": False,
        }
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        with self._lock:
            self._stats["files_quarantined"] = int(self._stats.get("files_quarantined", 0)) + len(moved)
            self._stats["bytes_reclaimed"] = int(self._stats.get("bytes_reclaimed", 0)) + total_bytes
        mb = round(total_bytes / (1024 * 1024), 2)
        entry = self._record_ledger(
            ring=0,
            kind="quarantine_files",
            title=f"Quarantined {len(moved)} clutter file(s) ({mb} MB)",
            summary=f"Moved {len(moved)} file(s) to reversible quarantine batch `{batch_id}` ({reason}).",
            undoable=True,
            metadata={"batch_id": batch_id, "manifest_path": str(batch_dir / "manifest.json"), "count": len(moved), "bytes": total_bytes},
            ronova_context={"count": len(moved), "bytes_reclaimed": total_bytes, "target_label": reason, "undoable": True},
        )
        manifest["ronova"] = entry.get("metadata", {}).get("ronova")
        manifest["undo_dialog"] = entry.get("undo_dialog", "")
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        return {"ok": True, "batch_id": batch_id, "moved": moved, "total_bytes": total_bytes, "ledger_entry": entry}

    async def scan_downloads_and_temp(
        self,
        downloads_dir: Path | str | None = None,
        *,
        auto_index: bool = True,
    ) -> dict[str, Any]:
        target_dir = Path(downloads_dir) if downloads_dir is not None else self._downloads_dir
        if not target_dir.is_dir():
            return {"ok": True, "skipped": True, "reason": "downloads_dir_missing"}

        now_ts = self._now_dt_provider().timestamp()
        min_age_s = max(24.0, float(self._config.get("stale_temp_age_hours", 48.0))) * 3600.0
        indexer = self._resolve(self._indexer, "indexer", "knowledge_indexer")

        indexed_now: list[str] = []
        clutter_candidates: list[dict[str, Any]] = []

        direct_files = sorted(
            (p for p in target_dir.iterdir() if p.is_file() and not p.is_symlink()),
            key=lambda p: p.name.lower(),
        )
        for fp in direct_files:
            try:
                st = fp.stat()
            except OSError:
                continue
            ext = fp.suffix.lower()
            age_s = max(0.0, now_ts - float(st.st_mtime))

            # Auto-index fresh readable documents (non-temp)
            if auto_index and ext in INDEXABLE_DOC_EXTS and st.st_size <= MAX_INDEXABLE_BYTES:
                fp_key = str(fp)
                prev_mtime = self._indexed_downloads.get(fp_key)
                if prev_mtime is None or float(st.st_mtime) > float(prev_mtime):
                    did_index = False
                    if indexer is not None and hasattr(indexer, "index_file"):
                        try:
                            res_idx = indexer.index_file(str(fp))
                            if inspect.isawaitable(res_idx):
                                await res_idx
                            did_index = True
                        except Exception:
                            logger.debug("Steward failed auto-indexing %s", fp, exc_info=True)
                    else:
                        did_index = True
                    if did_index:
                        with self._lock:
                            self._indexed_downloads[fp_key] = float(st.st_mtime)
                            self._stats["docs_indexed"] = int(self._stats.get("docs_indexed", 0)) + 1
                        indexed_now.append(fp.name)

            # Never quarantine files newer than min_age_s
            if age_s < min_age_s:
                continue

            if ext in TEMP_CLUTTER_EXTS or fp.name.lower().endswith(".log.old"):
                clutter_candidates.append(
                    {"path": str(fp), "name": fp.name, "size_bytes": int(st.st_size), "reason": "stale_temp"}
                )
                continue

            m = _DUP_COPY_RE.match(fp.name)
            if m:
                canon_name = f"{m.group('base').rstrip()}{m.group('ext') or ''}"
                canon_path = target_dir / canon_name
                if canon_path.is_file() and canon_path != fp:
                    dup_hash = await asyncio.to_thread(_sha256_file, fp)
                    canon_hash = await asyncio.to_thread(_sha256_file, canon_path)
                    if dup_hash and canon_hash and dup_hash == canon_hash:
                        clutter_candidates.append(
                            {
                                "path": str(fp),
                                "name": fp.name,
                                "size_bytes": int(st.st_size),
                                "reason": f"exact_duplicate_of:{canon_name}",
                            }
                        )

        if indexed_now:
            self._record_ledger(
                ring=0,
                kind="downloads_indexed",
                title=f"Auto-indexed {len(indexed_now)} file(s) from {target_dir.name}",
                summary=", ".join(indexed_now[:6]) + ("..." if len(indexed_now) > 6 else ""),
                undoable=False,
                metadata={"dir": str(target_dir), "files": indexed_now[:20]},
                ronova_context={"count": len(indexed_now), "target_label": target_dir.name},
            )
        else:
            self._persist()

        quarantined: dict[str, Any] | None = None
        proposal: dict[str, Any] | None = None
        if clutter_candidates:
            total_bytes = sum(int(c["size_bytes"]) for c in clutter_candidates)
            total_mb = round(total_bytes / (1024 * 1024), 2)
            if bool(self._config.get("auto_quarantine_temp", False)):
                quarantined = await asyncio.to_thread(
                    self._quarantine_files,
                    [Path(c["path"]) for c in clutter_candidates],
                    reason=f"auto_sweep:{target_dir.name}",
                )
            else:
                dedupe_sig = hashlib.sha256(
                    "|".join(sorted(c["path"] for c in clutter_candidates)).encode("utf-8")
                ).hexdigest()[:12]
                names = ", ".join(c["name"] for c in clutter_candidates[:5])
                proposal, _ = self._stage_proposal(
                    kind="quarantine_clutter",
                    dedupe_key=f"clutter:{target_dir}:{dedupe_sig}",
                    title=f"Quarantine {len(clutter_candidates)} stale file(s) ({total_mb} MB)",
                    summary=f"Found stale temp files & exact duplicates in {target_dir.name}: {names}. Reversible with 1-click Undo.",
                    payload={"files": clutter_candidates, "downloads_dir": str(target_dir)},
                    verified_value=0.75,
                    flow_depth=0.25,
                    ronova_context={"count": len(clutter_candidates), "bytes_reclaimed": total_bytes, "target_label": target_dir.name, "undoable": True},
                )

        return {
            "ok": True,
            "indexed": indexed_now,
            "clutter_count": len(clutter_candidates),
            "clutter": clutter_candidates,
            "quarantined": quarantined,
            "proposal": proposal,
        }

    async def inspect_system_pressure(self, vitals: Mapping[str, Any] | None = None) -> dict[str, Any]:
        procs = await asyncio.to_thread(self._process_scanner)
        if not procs:
            return {"ok": True, "orphans": [], "hogs": [], "reaped": []}

        ram_pct = float((vitals or {}).get("ram_percent") or 0.0)
        if ram_pct <= 0.0 and self._state is not None and hasattr(self._state, "get_fact"):
            try:
                ram_pct = float(self._state.get_fact("vitals.ram_percent") or 0.0)
            except Exception:
                ram_pct = 0.0

        live_pids = {int(p.get("pid") or 0) for p in procs}
        self_pids = {os.getpid(), os.getppid()}
        orphans: list[dict[str, Any]] = []
        hogs: list[dict[str, Any]] = []
        reaped: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []
        diagnostic_miniapps: list[dict[str, Any]] = []

        for proc in procs:
            pid = int(proc.get("pid") or 0)
            ppid = int(proc.get("ppid") or 0)
            name = str(proc.get("name") or "")
            name_low = name.lower()
            cmd_low = str(proc.get("cmdline") or "").lower()
            rss_mb = float(proc.get("rss_mb") or 0.0)
            has_win = bool(proc.get("has_window", False))
            age_s = float(proc.get("age_s") or 0.0)

            if pid <= 4 or pid in self_pids or name_low in PROTECTED_PROCESS_NAMES:
                continue

            is_orphan_marker = any(m in name_low or m in cmd_low for m in ORPHAN_ALLOWLIST_MARKERS)
            is_dead_parent_orphan = (
                ppid > 4
                and ppid not in live_pids
                and (not has_win)
                and age_s >= 1800.0
                and is_orphan_marker
            )
            if is_dead_parent_orphan:
                orphans.append(proc)
                if bool(self._config.get("auto_reap_orphans", False)):
                    ok_kill, detail = await asyncio.to_thread(self._process_killer, pid, name)
                    reaped.append({"pid": pid, "name": name, "ok": ok_kill, "detail": detail})
                    if ok_kill:
                        with self._lock:
                            self._stats["processes_reaped"] = int(self._stats.get("processes_reaped", 0)) + 1
                        self._record_ledger(
                            ring=0,
                            kind="reap_orphan",
                            title=f"Reaped orphan worker {name} (PID {pid})",
                            summary=f"Terminated dead-parent headless worker freeing ~{rss_mb:.0f} MB RAM ({detail}).",
                            undoable=False,
                            metadata={"pid": pid, "name": name, "rss_mb": rss_mb},
                            ronova_context={"ram_percent": ram_pct, "bytes_reclaimed": int(rss_mb * 1024 * 1024), "target_label": f"{name} (PID {pid})"},
                        )
                else:
                    prop, _ = self._stage_proposal(
                        kind="reap_process",
                        dedupe_key=f"reap:{pid}:{name_low}",
                        title=f"Reap orphan {name} (PID {pid}, {rss_mb:.0f} MB)",
                        summary=f"Headless worker with dead parent (PPID {ppid}) running for {int(age_s // 60)}m.",
                        payload={"pid": pid, "name": name, "rss_mb": rss_mb, "reason": "dead_parent_orphan"},
                        verified_value=0.82,
                        flow_depth=0.20,
                        ronova_context={"ram_percent": ram_pct, "target_label": f"{name} (PID {pid})"},
                    )
                    proposals.append(prop)
                    diag = self._bridge_diagnostic_miniapp(
                        friction_kind="reap_orphan", target_key=f"{name_low}:{pid}",
                        title=f"Orphan Process Diagnostics ({name})", summary=f"Headless worker PID {pid} ({rss_mb:.0f} MB) with dead parent {ppid}.",
                        proposal=prop, pid=pid, process_name=name, ram_percent=ram_pct,
                    )
                    if diag and diag.get("spawned"):
                        diagnostic_miniapps.append(diag)
                continue

            # Foreground / heavy memory hogs: NEVER auto-kill! Always stage Ring-1 proposal.
            if ram_pct >= 85.0 and rss_mb >= 2048.0:
                hogs.append(proc)
                prop, _ = self._stage_proposal(
                    kind="reap_process",
                    dedupe_key=f"reap:{pid}:{name_low}",
                    title=f"Reclaim {rss_mb / 1024:.1f} GB from {name} (PID {pid})",
                    summary=f"RAM is at {ram_pct:.0f}%. Confirm if you want to terminate {name} (PID {pid}).",
                    payload={"pid": pid, "name": name, "rss_mb": rss_mb, "reason": "high_ram_hog"},
                    verified_value=0.86,
                    flow_depth=0.35,
                    ronova_context={"ram_percent": ram_pct, "bytes_reclaimed": int(rss_mb * 1024 * 1024), "target_label": f"{name} (PID {pid})"},
                )
                proposals.append(prop)
                diag = self._bridge_diagnostic_miniapp(
                    friction_kind="reap_process", target_key=f"{name_low}:{pid}",
                    title=f"High-RAM Diagnostics ({name})", summary=f"RAM at {ram_pct:.0f}%; {name} PID {pid} using {rss_mb / 1024:.1f} GB.",
                    proposal=prop, pid=pid, process_name=name, ram_percent=ram_pct,
                )
                if diag and diag.get("spawned"):
                    diagnostic_miniapps.append(diag)

        # Dev Port-Collision & Orphan Dev-Server Medic
        port_issues: list[dict[str, Any]] = []
        if bool(self._config.get("dev_port_medic_enabled", True)):
            try:
                listeners = await asyncio.to_thread(self._port_scanner)
            except Exception:
                listeners = []
            proc_by_pid = {int(p.get("pid") or 0): p for p in procs}
            for lst in listeners or []:
                l_port = int(lst.get("port") or 0)
                l_pid = int(lst.get("pid") or 0)
                l_name = str(lst.get("name") or "")
                l_name_low = l_name.lower()
                if l_port <= 0 or l_pid <= 4 or l_pid in self_pids or l_name_low in PROTECTED_PROCESS_NAMES:
                    continue
                pinfo = proc_by_pid.get(l_pid) or {}
                l_ppid = int(pinfo.get("ppid") or 0)
                l_has_win = bool(pinfo.get("has_window", False))
                l_age = float(pinfo.get("age_s") or 0.0)
                is_zombie_listener = (
                    (l_ppid > 4 and l_ppid not in live_pids and not l_has_win and l_age >= 600.0)
                    or bool(lst.get("orphaned"))
                )
                if is_zombie_listener:
                    port_issues.append({"port": l_port, "pid": l_pid, "name": l_name or "dev_server"})
                    with self._lock:
                        self._stats["dev_ports_flagged"] = int(self._stats.get("dev_ports_flagged", 0)) + 1
                    prop, _ = self._stage_proposal(
                        kind="reap_process",
                        dedupe_key=f"dev_port:{l_port}:{l_pid}",
                        title=f"Free stuck dev port :{l_port} ({l_name or 'process'} PID {l_pid})",
                        summary=f"Orphaned headless listener holding localhost:{l_port} (dead parent PPID {l_ppid}). Confirm to terminate.",
                        payload={"pid": l_pid, "name": l_name or "python.exe", "port": l_port, "reason": "stuck_dev_port"},
                        verified_value=0.84,
                        flow_depth=0.22,
                        ronova_context={"ram_percent": ram_pct, "target_label": f":{l_port}"},
                    )
                    proposals.append(prop)
                    diag = self._bridge_diagnostic_miniapp(
                        friction_kind="reap_process", target_key=f"dev_port:{l_port}",
                        title=f"Dev Port :{l_port} Rescue Console", summary=f"Orphaned listener {l_name or 'dev_server'} (PID {l_pid}) holding localhost:{l_port}.",
                        proposal=prop, pid=l_pid, port=l_port, process_name=l_name or "python.exe", ram_percent=ram_pct,
                    )
                    if diag and diag.get("spawned"):
                        diagnostic_miniapps.append(diag)

        return {"ok": True, "orphans": orphans, "hogs": hogs, "reaped": reaped, "port_issues": port_issues, "proposals": proposals, "diagnostic_miniapps": diagnostic_miniapps}

    async def inspect_dev_logs(self, workspace_path: str | None = None) -> dict[str, Any]:
        """Incrementally tail dev/build logs for secret-redacted tracebacks."""
        if not bool(self._config.get("dev_log_tailer_enabled", True)):
            return {"ok": True, "skipped": True, "crashes": []}
        workspaces = (
            [Path(workspace_path)]
            if workspace_path
            else (self._discover_known_workspaces() or [self._default_workspace_path()])
        )
        report = await asyncio.to_thread(
            self._dev_log_tailer.scan_once,
            log_paths=self._dev_log_paths,
            workspaces=workspaces,
        )
        for crash in report.get("crashes") or ():
            with self._lock:
                self._stats["dev_log_crashes_detected"] = int(self._stats.get("dev_log_crashes_detected", 0)) + 1
            log_name = Path(str(crash.get("log_path") or "dev.log")).name
            self._emit("steward.dev_log.traceback", crash, priority=Priority.HIGH)
            self._record_ledger(
                ring=0,
                kind="dev_log_traceback",
                title=f"{crash.get('runtime', 'dev')} {crash.get('exception_type', 'Error')} in {log_name}",
                summary=f"{crash.get('message', '')} ({crash.get('top_frame', '')})",
                undoable=False,
                metadata=crash,
            )
        return report

    async def inspect_dev_wingman(
        self,
        *,
        workspace_path: str | None = None,
        crashes: Sequence[Mapping[str, Any]] | None = None,
        error_text: str = "",
        changed_files: Sequence[str] | None = None,
        git_velocity: Mapping[str, Any] | None = None,
        clipboard_text: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Fuse tracebacks, git velocity, and clipboard clues into a redacted diagnostic brief."""
        if not bool(self._config.get("dev_wingman_enabled", True)):
            return {"ok": True, "skipped": True, "emitted": False, "brief": {}}
        ws = Path(workspace_path) if workspace_path else self._default_workspace_path()
        brief = dev_wingman.build_diagnostic_brief(
            traceback_text=error_text,
            crashes=crashes,
            changed_files=changed_files,
            git_velocity=git_velocity or self._dev_wingman.latest_git_velocity(),
            clipboard_text=clipboard_text,
            clipboard_signal=self._dev_wingman.latest_clipboard_signal(),
            repo_root=ws,
        )
        emit, reason = self._dev_wingman.should_emit(brief, force=force)
        if emit:
            with self._lock:
                self._stats["dev_wingman_briefs_emitted"] = int(self._stats.get("dev_wingman_briefs_emitted", 0)) + 1
            self._emit("steward.dev_wingman.brief", brief, priority=Priority.HIGH)
            self._record_ledger(
                ring=0,
                kind="dev_wingman_brief",
                title=str(brief.get("title") or "DevWingman diagnostic brief"),
                summary=str(brief.get("summary") or ""),
                undoable=False,
                metadata=brief,
            )
        return {"ok": True, "emitted": emit, "suppressed_reason": reason, "brief": brief}

    def _discover_known_workspaces(self) -> list[Path]:
        if self._explicit_workspaces is not None:
            return [p for p in self._explicit_workspaces if p.is_dir()]
        now_m = self._clock()
        cached_ts, cached_list = self._discovered_workspaces_cache
        if cached_list and (now_m - cached_ts) < 300.0:
            return cached_list
        found: list[Path] = []
        seen: set[str] = set()
        proj_root = Path(__file__).resolve().parent.parent
        candidates: list[Path] = [proj_root]
        parent = proj_root.parent
        if parent.is_dir():
            try:
                for child in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
                    if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                        candidates.append(child)
            except OSError:
                pass
        for cand in candidates:
            key = os.path.normcase(str(cand.resolve(strict=False)))
            if key not in seen and cand.is_dir():
                seen.add(key)
                found.append(cand.resolve(strict=False))
        # Longest directory name first so more specific names match cleanly
        found.sort(key=lambda p: len(p.name), reverse=True)
        self._discovered_workspaces_cache = (now_m, found)
        return found

    def sync_active_workspace_from_window(
        self,
        window_title: str = "",
        process_name: str = "",
    ) -> dict[str, Any]:
        """Auto-switch Kiri's active workspace when the user focuses a known local project repo."""
        if not bool(self._config.get("auto_sync_workspace", True)):
            return {"ok": True, "synced": False, "reason": "disabled"}
        if self._state is None:
            return {"ok": True, "synced": False, "reason": "no_state"}
        title = str(window_title or "").strip()
        proc = str(process_name or "").strip()
        if not title:
            return {"ok": True, "synced": False, "reason": "empty_title"}
        blocked, b_reason = check_privacy_blackout(window_title=title, process_name=proc)
        if blocked:
            return {"ok": False, "synced": False, "reason": f"privacy_blackout:{b_reason}"}
        regime = classify_regime(proc, title)
        if regime not in ("coding", "terminal", "gamedev_3d"):
            return {"ok": True, "synced": False, "reason": f"non_dev_regime:{regime}"}

        title_low = title.lower()
        matched: Path | None = None
        for ws in self._discover_known_workspaces():
            nm = ws.name.strip()
            if len(nm) < 3:
                continue
            if re.search(rf"(?<![a-z0-9_]){re.escape(nm.lower())}(?![a-z0-9_])", title_low):
                matched = ws
                break
        if matched is None:
            return {"ok": True, "synced": False, "reason": "no_matching_workspace"}

        cur_raw = str(getattr(self._state, "active_workspace_path", "") or "").strip()
        if cur_raw and os.path.normcase(str(Path(cur_raw).resolve(strict=False))) == os.path.normcase(str(matched)):
            return {"ok": True, "synced": False, "reason": "already_active", "workspace": str(matched)}

        try:
            setattr(self._state, "active_workspace_path", str(matched))
        except Exception as exc:
            return {"ok": False, "synced": False, "error": str(exc)}

        self._last_workspace_sync_mono = self._clock()
        with self._lock:
            self._stats["workspace_auto_syncs"] = int(self._stats.get("workspace_auto_syncs", 0)) + 1
        entry = self._record_ledger(
            ring=0,
            kind="auto_workspace_sync",
            title=f"Auto-synced workspace → {matched.name}",
            summary=f"Detected active work in {proc or 'editor'} ('{title[:70]}'); switched Kiri workspace automatically.",
            undoable=False,
            metadata={"workspace": str(matched), "previous_workspace": cur_raw, "process": proc},
            ronova_context={"target_label": matched.name},
        )
        self._emit("steward.workspace.synced", {"workspace": str(matched), "previous": cur_raw, "process": proc})
        return {"ok": True, "synced": True, "workspace": str(matched), "previous": cur_raw, "ledger_entry": entry}

    def _triage_files_sync(self, moves: Sequence[Mapping[str, Any]], *, reason: str) -> dict[str, Any]:
        batch_id = f"triage_{uuid.uuid4().hex[:8]}"
        batch_dir = self._quarantine_dir / batch_id
        moved: list[dict[str, Any]] = []
        total_bytes = 0
        for spec in moves:
            src = Path(str(spec.get("src") or ""))
            dest = Path(str(spec.get("dest") or ""))
            if not src.is_file() or src.is_symlink() or src == dest:
                continue
            try:
                sz = int(src.stat().st_size)
                dest.parent.mkdir(parents=True, exist_ok=True)
                final_dest = dest
                if final_dest.exists():
                    stem = dest.stem
                    suf = dest.suffix
                    final_dest = dest.with_name(f"{stem}_{uuid.uuid4().hex[:4]}{suf}")
                shutil.move(str(src), str(final_dest))
                moved.append(
                    {
                        "original_path": str(src),
                        "quarantined_path": str(final_dest),
                        "name": src.name,
                        "category": str(spec.get("category") or "Other"),
                        "size_bytes": sz,
                    }
                )
                total_bytes += sz
            except Exception as exc:
                logger.debug("Steward triage move failed for %s: %s", src, exc)
        if not moved:
            return {"ok": False, "error": "no_files_triaged"}
        batch_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "batch_id": batch_id,
            "kind": "downloads_triage",
            "created_at": self._now_iso(),
            "reason": reason,
            "items": moved,
            "total_bytes": total_bytes,
            "undone": False,
        }
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        with self._lock:
            self._stats["files_triaged"] = int(self._stats.get("files_triaged", 0)) + len(moved)
        cats = sorted({str(m["category"]) for m in moved})
        entry = self._record_ledger(
            ring=0 if reason.startswith("auto") else 1,
            kind="triage_downloads",
            title=f"Organized {len(moved)} download(s) into {', '.join(cats[:3])}",
            summary=f"Sorted {len(moved)} file(s) into Organized/ subfolders (batch `{batch_id}`). Fully reversible via 1-click Undo.",
            undoable=True,
            metadata={"batch_id": batch_id, "manifest_path": str(batch_dir / "manifest.json"), "count": len(moved), "categories": cats},
            ronova_context={"count": len(moved), "bytes_reclaimed": total_bytes, "target_label": ", ".join(cats[:3]), "undoable": True},
        )
        manifest["ronova"] = entry.get("metadata", {}).get("ronova")
        manifest["undo_dialog"] = entry.get("undo_dialog", "")
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        return {"ok": True, "batch_id": batch_id, "moved": moved, "categories": cats, "ledger_entry": entry}

    async def triage_downloads_by_category(
        self,
        downloads_dir: Path | str | None = None,
        *,
        min_age_hours: float = 24.0,
        min_files: int = 3,
    ) -> dict[str, Any]:
        """Classify aged Downloads clutter into Organized/<Category>/ folders with 1-click Undo."""
        target_dir = Path(downloads_dir) if downloads_dir is not None else self._downloads_dir
        if not target_dir.is_dir():
            return {"ok": True, "skipped": True, "reason": "downloads_dir_missing"}

        now_ts = self._now_dt_provider().timestamp()
        min_age_s = max(0.0, float(min_age_hours)) * 3600.0
        plan: list[dict[str, Any]] = []
        for fp in sorted((p for p in target_dir.iterdir() if p.is_file() and not p.is_symlink()), key=lambda p: p.name.lower()):
            if fp.name.startswith("."):
                continue
            ext = fp.suffix.lower()
            if ext in TEMP_CLUTTER_EXTS:
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if max(0.0, now_ts - float(st.st_mtime)) < min_age_s:
                continue
            cat = ""
            for cat_name, exts in _DOWNLOAD_TRIAGE_RULES:
                if ext in exts:
                    cat = cat_name
                    break
            if not cat:
                continue
            plan.append(
                {
                    "src": str(fp),
                    "dest": str(target_dir / "Organized" / cat / fp.name),
                    "name": fp.name,
                    "category": cat,
                    "size_bytes": int(st.st_size),
                }
            )
        if len(plan) < max(1, int(min_files)):
            return {"ok": True, "skipped": True, "reason": "below_min_files", "candidate_count": len(plan)}

        if bool(self._config.get("auto_triage_downloads", False)):
            res = await asyncio.to_thread(self._triage_files_sync, plan, reason=f"auto_triage:{target_dir.name}")
            return {"ok": bool(res.get("ok")), "triaged": res, "candidate_count": len(plan)}

        cats = sorted({p["category"] for p in plan})
        sig = hashlib.sha256("|".join(sorted(p["src"] for p in plan)).encode("utf-8")).hexdigest()[:12]
        prop, _ = self._stage_proposal(
            kind="triage_downloads",
            dedupe_key=f"triage:{target_dir}:{sig}",
            title=f"Organize {len(plan)} download(s) into {', '.join(cats[:3])}",
            summary=f"Group {len(plan)} older file(s) in {target_dir.name} into Organized/<Category>/ subfolders. 1-click Undo supported.",
            payload={"moves": plan, "downloads_dir": str(target_dir), "categories": cats},
            verified_value=0.74,
            flow_depth=0.25,
            ronova_context={"count": len(plan), "bytes_reclaimed": sum(int(p["size_bytes"]) for p in plan), "target_label": ", ".join(cats[:3]), "undoable": True},
        )
        return {"ok": True, "candidate_count": len(plan), "categories": cats, "proposal": prop}

    def _can_run_shadow_furnace(self) -> bool:
        st = self._state
        if st is None:
            return True
        if bool(getattr(st, "fullscreen_active", False)):
            return False
        if hasattr(st, "get_fact"):
            try:
                on_ac = st.get_fact("vitals.on_ac")
                if on_ac is False:
                    return False
                cpu_pct = float(st.get_fact("vitals.cpu_percent") or 0.0)
                if cpu_pct >= 65.0:
                    return False
            except Exception:
                pass
        return True

    def _apply_verified_shadow_patch_sync(
        self,
        payload: Mapping[str, Any],
        *,
        ring: int = 1,
        proposal_id: str = "",
    ) -> dict[str, Any]:
        ws = Path(str(payload.get("workspace") or "")).resolve(strict=False)
        rel_file = str(payload.get("target_file") or "").replace("\\", "/").lstrip("./")
        if not ws.is_dir() or not rel_file:
            return {"ok": False, "error": "invalid_patch_workspace_or_file"}
        target = (ws / rel_file).resolve(strict=False)
        try:
            target.relative_to(ws)
        except ValueError:
            return {"ok": False, "error": "patch_target_escapes_workspace"}
        if not target.is_file() or target.is_symlink():
            return {"ok": False, "error": f"Target file missing: {rel_file}"}

        orig_bytes = target.read_bytes()
        live_sha = hashlib.sha256(orig_bytes).hexdigest()
        exp_sha = str(payload.get("expected_sha256") or "")
        if exp_sha and live_sha != exp_sha:
            return {"ok": False, "error": "file_modified_since_shadow_run"}

        cp_id = ""
        cp_mgr = self._resolve(self._checkpoint_manager, "checkpoint_manager")
        if cp_mgr is not None and hasattr(cp_mgr, "create_checkpoint"):
            try:
                cp_res = cp_mgr.create_checkpoint(
                    ws,
                    f"Pre-Steward shadow patch ({rel_file})",
                    files=[rel_file],
                    source="steward_pre_patch",
                )
                if isinstance(cp_res, Mapping) and cp_res.get("ok"):
                    cp_obj = cp_res.get("checkpoint") if isinstance(cp_res.get("checkpoint"), Mapping) else cp_res
                    cp_id = str(cp_obj.get("id") or cp_obj.get("checkpoint_id") or "")
            except Exception:
                cp_id = ""

        # Save byte-exact undo backup inside quarantine_dir so 1-click Undo always works
        batch_id = f"patch_{uuid.uuid4().hex[:8]}"
        batch_dir = self._quarantine_dir / batch_id
        batch_dir.mkdir(parents=True, exist_ok=True)
        backup_file = batch_dir / f"000_{target.name}"
        backup_file.write_bytes(orig_bytes)
        manifest = {
            "batch_id": batch_id,
            "kind": "shadow_patch_backup",
            "created_at": self._now_iso(),
            "reason": f"shadow_patch:{proposal_id or 'auto'}",
            "checkpoint_id": cp_id,
            "items": [
                {
                    "original_path": str(target),
                    "quarantined_path": str(backup_file),
                    "name": target.name,
                    "size_bytes": len(orig_bytes),
                }
            ],
            "undone": False,
        }
        _write_json_atomic(batch_dir / "manifest.json", manifest)

        patched_text = str(payload.get("patched_content") or "")
        if b"\r\n" in orig_bytes and "\r\n" not in patched_text:
            patched_bytes = patched_text.replace("\n", "\r\n").encode("utf-8")
        else:
            patched_bytes = patched_text.encode("utf-8")
        tmp_target = target.with_name(f".{target.name}.{os.getpid()}.steward.tmp")
        tmp_target.write_bytes(patched_bytes)
        os.replace(tmp_target, target)

        with self._lock:
            self._stats["shadow_patches_applied"] = int(self._stats.get("shadow_patches_applied", 0)) + 1
        tests_passed = list(payload.get("tests_passed") or [])
        entry = self._record_ledger(
            ring=ring,
            kind="apply_shadow_patch",
            title=f"Applied pytest-verified patch to {rel_file}",
            summary=f"Passed {len(tests_passed)} targeted test file(s). Backup `{batch_id}` ready for 1-click Undo.",
            undoable=True,
            metadata={
                "batch_id": batch_id,
                "manifest_path": str(batch_dir / "manifest.json"),
                "checkpoint_id": cp_id,
                "target_file": rel_file,
                "tests_passed": tests_passed,
            },
            ronova_context={"count": len(tests_passed) or 1, "target_label": rel_file, "undoable": True},
        )
        manifest["ronova"] = entry.get("metadata", {}).get("ronova")
        manifest["undo_dialog"] = entry.get("undo_dialog", "")
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        return {"ok": True, "target_file": rel_file, "checkpoint_id": cp_id, "ledger_entry": entry}

    async def _run_shadow_patch_furnace(
        self,
        ws: Path,
        *,
        target_py_files: Sequence[str],
        dirty_py_files: Sequence[str] = (),
        error_text: str = "",
        error_context: Mapping[str, Any] | None = None,
        image_b64: str | None = None,
        worktree_prefix: str = "shift",
        source: str = "ghost_shift",
        run_llm: bool = True,
        allow_furnace_when_blocked: bool = False,
    ) -> dict[str, Any]:
        """Isolate target Python files in a detached `.kiri_shadow/` git worktree and verify candidate fixes."""
        ws_resolved = ws.resolve(strict=False)
        all_py: list[str] = []
        seen_py: set[str] = set()
        for rel in (*list(target_py_files), *list(dirty_py_files)):
            norm = str(rel or "").replace("\\", "/").lstrip("./")
            if not norm or not norm.endswith(".py") or norm in seen_py:
                continue
            if norm.startswith(".kiri_shadow/") or "/.kiri_shadow/" in norm:
                continue
            src = (ws_resolved / norm).resolve(strict=False)
            try:
                norm_rel = src.relative_to(ws_resolved).as_posix()
            except ValueError:
                continue
            if norm_rel in seen_py or not src.is_file() or src.is_symlink():
                continue
            seen_py.add(norm_rel)
            all_py.append(norm_rel)
            if len(all_py) >= 20:
                break

        result: dict[str, Any] = {
            "ok": True,
            "worktree_created": False,
            "compile_checked": 0,
            "compile_failures": [],
            "targeted_tests": [],
            "shadow_pytest_ran": False,
            "shadow_pytest_passed": None,
            "reproduced": False,
            "llm_res": {},
            "candidates_count": 0,
            "candidates_tested": 0,
            "winner_payload": None,
            "shadow_cleaned": True,
            "error": "",
        }
        if not all_py:
            return result

        furnace_allowed = allow_furnace_when_blocked or self._can_run_shadow_furnace()
        run_id = f"{worktree_prefix}_{uuid.uuid4().hex[:8]}"
        shadow_dir = ws_resolved / ".kiri_shadow" / run_id
        compile_failures: list[str] = []
        compile_checked = 0
        targeted_tests: list[str] = []
        shadow_pytest_ran = False
        shadow_pytest_passed: bool | None = None
        shadow_cleaned = True

        try:
            shadow_dir.parent.mkdir(parents=True, exist_ok=True)
            wt_add = await asyncio.to_thread(
                subprocess.run,
                ["git", "worktree", "add", "--detach", str(shadow_dir), "HEAD"],
                cwd=str(ws_resolved),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
                check=False,
                **hidden_window_creationflags(),
            )
            if wt_add.returncode != 0:
                result["ok"] = False
                result["error"] = (wt_add.stderr or wt_add.stdout or "git_worktree_add_failed").strip()[:240]
                return result

            result["worktree_created"] = True
            shadow_resolved = shadow_dir.resolve(strict=False)
            orig_texts: dict[str, str] = {}
            orig_shas: dict[str, str] = {}
            for rel in all_py:
                src = ws_resolved / rel
                dst = (shadow_resolved / rel).resolve(strict=False)
                try:
                    dst.relative_to(shadow_resolved)
                except ValueError:
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                raw_b = src.read_bytes()
                orig_shas[rel] = hashlib.sha256(raw_b).hexdigest()
                orig_texts[rel] = raw_b.decode("utf-8", errors="replace").replace("\r\n", "\n")
                compile_checked += 1
                try:
                    py_compile.compile(str(dst), doraise=True)
                except py_compile.PyCompileError as exc:
                    compile_failures.append(f"{rel}: {exc.msg}")

            # Build targeted tests from AST reverse-import discovery + explicit error context test files
            discovered_tests = await asyncio.to_thread(discover_targeted_tests, shadow_resolved, all_py)
            seen_tests: set[str] = set()
            for t_rel in discovered_tests:
                if t_rel not in seen_tests and (shadow_resolved / t_rel).is_file():
                    seen_tests.add(t_rel)
                    targeted_tests.append(t_rel)
            if isinstance(error_context, Mapping):
                extra_tests: list[str] = []
                for ft in error_context.get("failed_tests") or ():
                    extra_tests.append(str(ft).split("::", 1)[0])
                for ef in error_context.get("files") or ():
                    bn = Path(str(ef)).name.lower()
                    if bn.startswith("test_") or bn.endswith("_test.py"):
                        extra_tests.append(str(ef))
                for et in extra_tests:
                    et_norm = et.replace("\\", "/").lstrip("./")
                    if et_norm and et_norm not in seen_tests and (shadow_resolved / et_norm).is_file():
                        seen_tests.add(et_norm)
                        targeted_tests.append(et_norm)
                    if len(targeted_tests) >= 6:
                        break

            failure_trace = "\n".join(compile_failures)
            if not compile_failures and targeted_tests and furnace_allowed:
                shadow_pytest_ran = True
                ok_pt, pt_out = await asyncio.to_thread(_run_pytest_in_shadow, shadow_resolved, targeted_tests)
                shadow_pytest_passed = ok_pt
                if not ok_pt:
                    failure_trace = pt_out

            reproduced = bool(compile_failures or (shadow_pytest_ran and shadow_pytest_passed is False))
            result["compile_checked"] = compile_checked
            result["compile_failures"] = compile_failures
            result["targeted_tests"] = targeted_tests
            result["shadow_pytest_ran"] = shadow_pytest_ran
            result["shadow_pytest_passed"] = shadow_pytest_passed
            result["reproduced"] = reproduced

            if run_llm and failure_trace and furnace_allowed:
                editable_rels = [
                    r for r in all_py
                    if r in orig_texts and not (Path(r).name.startswith("test_") or Path(r).name.endswith("_test.py"))
                ][:6] or [r for r in all_py if r in orig_texts][:3]
                files_blob = "\n\n".join(
                    f"=== FILE: {r} ===\n{orig_texts.get(r, '')[:6000]}"
                    for r in editable_rels
                )
                err_ctx_block = ""
                if error_text.strip():
                    err_ctx_block = f"Observed IDE/terminal error:\n{error_text.strip()[:1200]}\n\n"
                furnace_prompt = (
                    "You are Kiri's Shadow Patch Furnace running inside a detached git worktree on NVIDIA Key-2. "
                    "Propose up to 2 orthogonal minimal fixes for the failing Python build/test below. "
                    "Return STRICT JSON ONLY:\n"
                    '{"candidates": [{"rationale": "...", "file": "rel/path.py", "search": "exact existing snippet", "replace": "fixed snippet"}]}\n\n'
                    f"{err_ctx_block}"
                    f"Failing output:\n{failure_trace[:1500]}\n\n{files_blob}"
                )
                cand_llm = await self._call_subconscious_llm(
                    furnace_prompt,
                    deep=True,
                    max_tokens=1600,
                    image_b64=image_b64,
                )
                result["llm_res"] = cand_llm
                candidates = _parse_patch_candidates(cand_llm.get("text") or "") if cand_llm.get("ok") else []
                result["candidates_count"] = len(candidates)

                for cand in candidates:
                    c_rel = cand["file"]
                    if c_rel not in orig_texts:
                        continue
                    # Reset all copied workspace files in shadow_dir to clean baseline before testing candidate
                    for r_reset, txt_reset in orig_texts.items():
                        (shadow_resolved / r_reset).write_text(txt_reset, encoding="utf-8")
                    base_txt = orig_texts[c_rel]
                    if cand["search"] not in base_txt:
                        continue
                    c_dst = (shadow_resolved / c_rel).resolve(strict=False)
                    try:
                        c_dst.relative_to(shadow_resolved)
                    except ValueError:
                        continue
                    result["candidates_tested"] = int(result["candidates_tested"]) + 1
                    patched_txt = base_txt.replace(cand["search"], cand["replace"], 1)
                    c_dst.write_text(patched_txt, encoding="utf-8")

                    # Gate 1: py_compile across all isolated files
                    comp_ok = True
                    for r_chk in all_py:
                        try:
                            py_compile.compile(str(shadow_resolved / r_chk), doraise=True)
                        except py_compile.PyCompileError:
                            comp_ok = False
                            break
                    if not comp_ok:
                        continue

                    # Gate 2: targeted pytest must pass when tests exist
                    if targeted_tests:
                        pt_win, _pt_win_out = await asyncio.to_thread(
                            _run_pytest_in_shadow,
                            shadow_resolved,
                            targeted_tests,
                        )
                        if not pt_win:
                            continue

                    # Gate 3: non-empty unified diff
                    diff_lines = list(
                        difflib.unified_diff(
                            base_txt.splitlines(),
                            patched_txt.splitlines(),
                            fromfile=f"a/{c_rel}",
                            tofile=f"b/{c_rel}",
                            lineterm="",
                        )
                    )
                    unified_diff = "\n".join(diff_lines)
                    if not unified_diff.strip():
                        continue

                    winner_payload: dict[str, Any] = {
                        "workspace": str(ws_resolved),
                        "target_file": c_rel,
                        "expected_sha256": orig_shas[c_rel],
                        "patched_content": patched_txt,
                        "unified_diff": unified_diff[:8000],
                        "tests_passed": list(targeted_tests),
                        "rationale": cand["rationale"],
                        "source": source,
                    }
                    if isinstance(error_context, Mapping):
                        if error_context.get("fingerprint"):
                            winner_payload["error_fingerprint"] = str(error_context["fingerprint"])
                        if error_context.get("error_signature"):
                            winner_payload["error_signature"] = str(error_context["error_signature"])
                    result["winner_payload"] = winner_payload
                    break
        except Exception as exc:
            logger.debug("Shadow patch furnace error (%s): %s", source, exc)
            result["ok"] = False
            result["error"] = str(exc)[:240]
        finally:
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    ["git", "worktree", "remove", "--force", str(shadow_dir)],
                    cwd=str(ws_resolved),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8.0,
                    check=False,
                    **hidden_window_creationflags(),
                )
            except Exception:
                pass
            shutil.rmtree(shadow_dir, ignore_errors=True)
            if shadow_dir.parent.is_dir():
                try:
                    if not any(shadow_dir.parent.iterdir()):
                        shadow_dir.parent.rmdir()
                except OSError:
                    pass
            shadow_cleaned = not shadow_dir.exists()
            result["shadow_cleaned"] = shadow_cleaned

        return result

    async def solve_error_speculatively(
        self,
        error_text: str = "",
        *,
        workspace_path: str | Path | None = None,
        image_b64: str | None = None,
        source: str = "debug_spiral",
        force: bool = False,
    ) -> dict[str, Any]:
        """Silently isolate, reproduce, and verify a minimal patch for an observed error on NVIDIA Key-2."""
        from core.vision import extract_error_context_from_text

        ws = self._default_workspace_path(workspace_path)
        err_ctx = extract_error_context_from_text(error_text, workspace_root=ws)
        base_out: dict[str, Any] = {
            "ok": True,
            "attempted": False,
            "verified": False,
            "suppressed": False,
            "skipped": True,
            "reason": "",
            "source": source,
            "workspace": str(ws),
            "fingerprint": str(err_ctx.get("fingerprint") or ""),
            "error_context": err_ctx,
            "proposal": None,
            "auto_applied_patch": None,
            "shadow_cleaned": True,
            "targeted_tests": [],
            "compile_failures": [],
        }

        if not force and not bool(self._config.get("speculative_solver_enabled", True)):
            base_out["reason"] = "speculative_solver_disabled"
            return base_out

        blocked, b_reason = self._current_privacy_context()
        if blocked:
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            base_out["ok"] = False
            base_out["reason"] = f"privacy_blackout:{b_reason}"
            return base_out

        if not force and not self._can_run_shadow_furnace():
            base_out["reason"] = "shadow_furnace_blocked"
            return base_out

        now_m = self._clock()
        cd_s = max(10.0, float(self._config.get("speculative_solver_cooldown_s", 180.0)))
        if not force and (now_m - self._last_speculative_solve_mono) < cd_s:
            base_out["reason"] = "speculative_cooldown"
            return base_out

        is_git, dirty_files, _porcelain, _diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        if not is_git:
            base_out["reason"] = "not_git_repo"
            return base_out

        # Resolve both traceback-referenced workspace files (even if clean in git) and git-dirty Python files
        ref_candidates: list[str] = []
        for f_rel in err_ctx.get("files") or ():
            ref_candidates.append(str(f_rel))
        for ft in err_ctx.get("failed_tests") or ():
            ref_candidates.append(str(ft).split("::", 1)[0])

        ref_src: list[str] = []
        ref_tests: list[str] = []
        seen_ref: set[str] = set()
        for rc in ref_candidates:
            norm = rc.replace("\\", "/").lstrip("./")
            if not norm or not norm.endswith(".py") or norm in seen_ref:
                continue
            cand = (ws / norm).resolve(strict=False)
            try:
                norm_rel = cand.relative_to(ws.resolve(strict=False)).as_posix()
            except ValueError:
                continue
            if norm_rel in seen_ref or not cand.is_file() or cand.is_symlink():
                continue
            seen_ref.add(norm_rel)
            bn = Path(norm_rel).name.lower()
            if bn.startswith("test_") or bn.endswith("_test.py"):
                ref_tests.append(norm_rel)
            else:
                ref_src.append(norm_rel)

        imported_src = await asyncio.to_thread(discover_imported_source_files, ws, ref_tests) if ref_tests else []
        dirty_py = [f for f in dirty_files if f.endswith(".py") and (ws / f).is_file()]

        target_py: list[str] = []
        seen_target: set[str] = set()
        for item in (*ref_src, *imported_src, *dirty_py, *ref_tests):
            if item not in seen_target:
                seen_target.add(item)
                target_py.append(item)
        if not target_py:
            base_out["reason"] = "no_target_python_files"
            return base_out

        fp = str(err_ctx.get("fingerprint") or "")
        if not fp:
            h = hashlib.sha256()
            for tp in sorted(target_py[:10]):
                h.update(tp.encode("utf-8", errors="replace"))
                try:
                    h.update((ws / tp).read_bytes()[:4096])
                except OSError:
                    pass
            fp = h.hexdigest()[:16]
        base_out["fingerprint"] = fp

        fp_key = f"{ws}:{fp}"
        with self._lock:
            if not force and fp_key in self._speculative_fingerprints:
                base_out["reason"] = "duplicate_error_fingerprint"
                return base_out

        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is not None and str(getattr(gov, "mode", "") or "").lower() == "survival_offline":
            base_out["reason"] = "survival_offline"
            return base_out

        brain = self._resolve(self._brain, "brain")
        if brain is not None:
            nv_key_count = 0
            if hasattr(brain, "_resolve_provider_api_keys"):
                try:
                    nv_key_count = len(brain._resolve_provider_api_keys("nvidia"))
                except Exception:
                    nv_key_count = 0
            if bool(getattr(brain, "is_foreground_busy", False)) and nv_key_count < 2:
                with self._lock:
                    self._stats["foreground_yields"] = int(self._stats.get("foreground_yields", 0)) + 1
                self._persist()
                base_out["ok"] = False
                base_out["reason"] = "foreground_busy_single_key"
                return base_out

        furnace = await self._run_shadow_patch_furnace(
            ws,
            target_py_files=target_py,
            dirty_py_files=dirty_py,
            error_text=error_text,
            error_context={**err_ctx, "fingerprint": fp},
            image_b64=image_b64,
            worktree_prefix="solve",
            source=source,
            run_llm=True,
            allow_furnace_when_blocked=bool(force),
        )
        base_out["shadow_cleaned"] = bool(furnace["shadow_cleaned"])
        base_out["targeted_tests"] = list(furnace["targeted_tests"])
        base_out["compile_failures"] = list(furnace["compile_failures"])

        if not furnace["reproduced"]:
            base_out["reason"] = "no_reproducible_failure" if furnace["worktree_created"] else (furnace["error"] or "worktree_failed")
            return base_out

        with self._lock:
            self._stats["speculative_solves_attempted"] = int(self._stats.get("speculative_solves_attempted", 0)) + 1
            self._last_speculative_solve_mono = now_m
            self._speculative_fingerprints[fp_key] = self._now_iso()
            if len(self._speculative_fingerprints) > 100:
                oldest_keys = list(self._speculative_fingerprints.keys())[:-100]
                for ok_k in oldest_keys:
                    self._speculative_fingerprints.pop(ok_k, None)

        base_out["attempted"] = True
        base_out["skipped"] = False

        winner = furnace["winner_payload"]
        if winner is not None:
            with self._lock:
                self._stats["shadow_patches_verified"] = int(self._stats.get("shadow_patches_verified", 0)) + 1
                self._stats["speculative_solves_verified"] = int(self._stats.get("speculative_solves_verified", 0)) + 1

            prop: dict[str, Any] | None = None
            auto_applied: dict[str, Any] | None = None
            if bool(self._config.get("auto_apply_verified_patches", False)):
                auto_applied = await asyncio.to_thread(
                    self._apply_verified_shadow_patch_sync,
                    winner,
                    ring=0,
                    proposal_id="auto_speculative",
                )
            else:
                tests_passed = list(winner.get("tests_passed") or [])
                prop, _ = self._stage_proposal(
                    kind="apply_shadow_patch",
                    dedupe_key=f"shadow_patch:{ws}:{winner['target_file']}:{winner['expected_sha256'][:12]}",
                    title=f"Verified patch ready for {winner['target_file']}",
                    summary=f"{winner['rationale']} (Verified via py_compile"
                    + (f" + {len(tests_passed)} pytest suite(s)" if tests_passed else "")
                    + ").",
                    payload=winner,
                    verified_value=0.93,
                    flow_depth=0.15,
                    ronova_context={"count": len(tests_passed) or 1, "target_label": str(winner["target_file"]), "undoable": True},
                )
            self._persist()
            base_out["verified"] = True
            base_out["proposal"] = prop
            base_out["auto_applied_patch"] = auto_applied
            self._emit(
                "steward.speculative_fix.verified",
                {
                    "workspace": str(ws),
                    "target_file": winner["target_file"],
                    "fingerprint": fp,
                    "error_signature": str(err_ctx.get("error_signature") or ""),
                    "source": source,
                    "tests_passed": list(winner.get("tests_passed") or []),
                    "unified_diff": winner["unified_diff"],
                    "proposal": prop,
                    "auto_applied_patch": auto_applied,
                },
            )
            return base_out

        # Suppress unverified guesses completely: ZERO proposals or nudges staged!
        with self._lock:
            self._stats["speculative_solves_suppressed"] = int(self._stats.get("speculative_solves_suppressed", 0)) + 1
        self._persist()
        llm_res = furnace.get("llm_res") if isinstance(furnace.get("llm_res"), Mapping) else {}
        if not llm_res.get("ok") and llm_res.get("reason"):
            suppressed_reason = str(llm_res["reason"])
        elif not llm_res.get("ok") and llm_res.get("error"):
            suppressed_reason = str(llm_res["error"])
        elif int(furnace.get("candidates_count") or 0) == 0:
            suppressed_reason = "no_valid_candidates"
        else:
            suppressed_reason = "candidate_verification_failed"
        base_out["suppressed"] = True
        base_out["reason"] = suppressed_reason
        return base_out

    async def run_ghost_shift(
        self,
        workspace_path: str | Path | None = None,
        *,
        trigger: str = "idle",
        force: bool = False,
    ) -> dict[str, Any]:
        del force
        ws = self._default_workspace_path(workspace_path)
        is_git, dirty_files, _porcelain, diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        dirty_py = [f for f in dirty_files if f.endswith(".py") and (ws / f).is_file()]

        compile_failures: list[str] = []
        compile_checked = 0
        targeted_tests: list[str] = []
        shadow_pytest_ran = False
        shadow_pytest_passed: bool | None = None
        verified_patch_proposal: dict[str, Any] | None = None
        auto_applied_patch: dict[str, Any] | None = None
        shadow_cleaned = True

        if is_git and dirty_py:
            furnace = await self._run_shadow_patch_furnace(
                ws,
                target_py_files=dirty_py,
                dirty_py_files=dirty_py,
                worktree_prefix="shift",
                source="ghost_shift",
                run_llm=True,
            )
            compile_checked = int(furnace["compile_checked"])
            compile_failures = list(furnace["compile_failures"])
            targeted_tests = list(furnace["targeted_tests"])
            shadow_pytest_ran = bool(furnace["shadow_pytest_ran"])
            shadow_pytest_passed = furnace["shadow_pytest_passed"]
            shadow_cleaned = bool(furnace["shadow_cleaned"])
            winner = furnace["winner_payload"]
            if winner is not None:
                with self._lock:
                    self._stats["shadow_patches_verified"] = int(self._stats.get("shadow_patches_verified", 0)) + 1
                if bool(self._config.get("auto_apply_verified_patches", False)):
                    auto_applied_patch = await asyncio.to_thread(
                        self._apply_verified_shadow_patch_sync,
                        winner,
                        ring=0,
                        proposal_id="auto_furnace",
                    )
                else:
                    tests_passed = list(winner.get("tests_passed") or [])
                    verified_patch_proposal, _ = self._stage_proposal(
                        kind="apply_shadow_patch",
                        dedupe_key=f"shadow_patch:{ws}:{winner['target_file']}:{winner['expected_sha256'][:12]}",
                        title=f"Verified patch ready for {winner['target_file']}",
                        summary=f"{winner['rationale']} (Verified via py_compile"
                        + (f" + {len(tests_passed)} pytest suite(s)" if tests_passed else "")
                        + ").",
                        payload=winner,
                        verified_value=0.92,
                        flow_depth=0.15,
                        ronova_context={"count": len(tests_passed) or 1, "target_label": str(winner["target_file"]), "undoable": True},
                    )

        # Reconstruct unfinished intent (privacy-filtered)
        recall_snippets: list[str] = []
        recall = self._resolve(self._recall_engine, "recall_engine")
        if recall is not None and hasattr(recall, "summarize_activity"):
            try:
                summary = await asyncio.to_thread(recall.summarize_activity, 6.0)
                if isinstance(summary, Mapping):
                    for app_item in (summary.get("top_apps") or [])[:4]:
                        nm = str(app_item.get("app") or app_item.get("name") or "") if isinstance(app_item, Mapping) else str(app_item)
                        if nm and not check_privacy_blackout(process_name=nm)[0]:
                            recall_snippets.append(nm)
            except Exception:
                pass

        recent_fixes: list[str] = []
        exp = self._resolve(self._experience_engine, "experience_engine")
        if exp is not None and hasattr(exp, "list_fixes"):
            try:
                for fx in (exp.list_fixes(limit=4) or []):
                    sig = str(fx.get("error_signature") or "").strip()
                    if sig:
                        recent_fixes.append(sig[:100])
            except Exception:
                pass

        fallback_summary = (
            f"Checked {compile_checked} dirty Python file(s) in isolated shadow worktree "
            f"({len(compile_failures)} syntax error(s))."
            if compile_checked
            else f"Workspace {ws.name} has {len(dirty_files)} dirty file(s) ready for resume."
        )
        if verified_patch_proposal is not None:
            fallback_summary += f" Verified patch ready for {verified_patch_proposal['payload']['target_file']}."
        elif compile_failures:
            fallback_summary += " Failing: " + "; ".join(compile_failures[:3])

        llm_prompt = (
            "You are Kiri's silent overnight subconscious Steward running on NVIDIA Key-2. "
            "Produce a crisp 3-bullet Return Handover brief (no roleplay, no fluff):\n"
            f"- Workspace: {ws.name}\n"
            f"- Dirty files ({len(dirty_files)}): {', '.join(dirty_files[:12]) or 'none'}\n"
            f"- Diff stat:\n{diff_stat[:600] or '(none)'}\n"
            f"- Shadow py_compile checked: {compile_checked}, failures: {compile_failures[:5]}\n"
            f"- Targeted tests: {targeted_tests}, baseline passed: {shadow_pytest_passed}\n"
            f"- Verified shadow patch staged: {bool(verified_patch_proposal or auto_applied_patch)}\n"
            f"- Recent apps: {', '.join(recall_snippets) or 'unknown'}\n"
            f"- Recent error signatures: {', '.join(recent_fixes) or 'none'}"
        )
        llm_res = await self._call_subconscious_llm(llm_prompt, deep=True, max_tokens=500)
        brief_text = llm_res["text"] if (llm_res.get("ok") and llm_res.get("text")) else fallback_summary

        with self._lock:
            self._stats["ghost_shifts_run"] = int(self._stats.get("ghost_shifts_run", 0)) + 1
            pending_count = sum(1 for p in self._proposals if p.get("status") == "pending")
            self._handover = {
                "id": f"ho_{uuid.uuid4().hex[:8]}",
                "ts": self._now_iso(),
                "trigger": trigger,
                "workspace": str(ws),
                "where_you_left_off": f"{len(dirty_files)} uncommitted file(s) in {ws.name}" if dirty_files else f"Clean tree in {ws.name}",
                "ghost_shift_summary": brief_text[:1000],
                "compile_checked": compile_checked,
                "compile_failures": compile_failures,
                "targeted_tests": targeted_tests,
                "verified_patch_ready": bool(verified_patch_proposal),
                "system_handled_count": len(self._ledger),
                "pending_proposals_count": pending_count,
                "resume_prompt": f"Resume {ws.name} from Ghost-Shift handover: {brief_text[:300]}",
                "acked": False,
                "used_model": str(llm_res.get("model") or "local_deterministic"),
            }
        self._persist()
        prop, _ = self._stage_proposal(
            kind="ghost_shift_brief",
            dedupe_key=f"ghost_shift:{ws}",
            title=f"Ghost-Shift handover ready ({ws.name})",
            summary=brief_text[:280],
            payload={"workspace": str(ws), "compile_failures": compile_failures, "resume_prompt": self._handover["resume_prompt"]},
            verified_value=0.80,
            flow_depth=0.15,
            ronova_context={"count": len(compile_failures) or 1, "target_label": ws.name},
        )
        out = {
            "ok": True,
            "workspace": str(ws),
            "compile_checked": compile_checked,
            "compile_failures": compile_failures,
            "targeted_tests": targeted_tests,
            "shadow_pytest_ran": shadow_pytest_ran,
            "shadow_pytest_passed": shadow_pytest_passed,
            "verified_patch_proposal": verified_patch_proposal,
            "auto_applied_patch": auto_applied_patch,
            "shadow_cleaned": shadow_cleaned,
            "handover": dict(self._handover),
            "llm_used": bool(llm_res.get("ok")),
            "proposal": prop,
        }
        self._emit("steward.ghost_shift.finished", out)
        return out

    async def propose_som_desktop_rescue(
        self, *, target_hwnd: int | None = None, window_title: str = "", process_name: str = "",
        diagnosis: str = "", workspace_path: Path | str | None = None,
        snapshot: Any = None, elements: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        """Stage a concrete Ring-1 som_desktop_rescue proposal guarded by FullscreenSnapshot/Decision."""
        som_synapse = win32_window_steward_synapse.attach_som_rescue_hooks(self)
        eff_hwnd = int(target_hwnd) if isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool) and target_hwnd > 0 else None
        live_snap, fs_decision = som_synapse.evaluate_window_guard(snapshot, hwnd=eff_hwnd)
        if fs_decision.is_fullscreen:
            return {
                "ok": True, "grounded": False, "suppressed": True,
                "reason": f"fullscreen_guard:{fs_decision.reason}",
                "fullscreen_decision": {"is_fullscreen": True, "reason": str(fs_decision.reason)},
                "som_rescue": None, "proposal": None, "diagnostic_miniapp": None,
            }
        cfg_lvl = _normalize_ronova_drama_level(str(self._config.get("ronova_drama_level") or "auto"), allow_auto=True)
        eff_title, eff_proc = window_title or live_snap.title, process_name or live_snap.process
        som_rescue = await som_synapse.collect_som_rescue_context(
            target_hwnd=eff_hwnd, window_title=eff_title, process_name=eff_proc, diagnosis=diagnosis,
            snapshot=live_snap, elements=elements, vagus_regime=self.current_vagus_regime(),
            error_streak=self.recent_error_streak(), drama_override="" if cfg_lvl == "auto" else cfg_lvl,
        )
        act = som_rescue.get("one_click_action")
        if not som_rescue.get("grounded") or not isinstance(act, Mapping):
            return {
                "ok": True, "grounded": False, "suppressed": False,
                "reason": str(som_rescue.get("reason") or "no_safe_som_targets"),
                "som_rescue": som_rescue, "proposal": None, "diagnostic_miniapp": None,
            }
        label = str(act.get("label") or f"SoM #{act.get('som_id')}")
        prop, _ = self._stage_proposal(
            kind="som_desktop_rescue",
            dedupe_key=f"som_rescue:{act.get('hwnd') or 0}:{act.get('som_id') or 0}:{self._today_str()}",
            title=f"1-Click SoM Rescue: Click '{label}' ({eff_proc or 'desktop'})",
            summary=f"Grounded SoM #{act['som_id']} ({act.get('control_type') or 'Control'}) at ({act['x']}, {act['y']}) in '{eff_title or eff_proc or 'active window'}'.",
            payload={"window_title": eff_title, "process": eff_proc, "diagnosis": diagnosis, "som_rescue": som_rescue},
            verified_value=0.88, flow_depth=0.25,
            ronova_context={"target_label": label, "count": len(som_rescue.get("targets") or ())},
        )
        ws = self._default_workspace_path(workspace_path)
        diag = self._bridge_diagnostic_miniapp(
            friction_kind="som_desktop_rescue", target_key=f"som:{eff_proc or ws.name}:{act.get('som_id')}",
            title=f"SoM Desktop Rescue ({label})", summary=prop["summary"][:240], proposal=prop,
            process_name=eff_proc, metadata={"workspace": str(ws), "som_id": act.get("som_id"), "x": act.get("x"), "y": act.get("y")}, force=True,
        )
        out = {"ok": True, "grounded": True, "suppressed": False, "som_rescue": som_rescue, "proposal": prop, "diagnostic_miniapp": diag}
        self._emit("steward.som_rescue.proposed", out)
        return out

    async def on_debug_spiral_event(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Event-driven speculative error solver + RAM-only 120B VL visual diagnosis fallback on Key-2."""
        from core.vision import capture_error_screen_context

        p = dict(payload or {})
        ws = self._default_workspace_path(p.get("workspace_path") or p.get("workspace"))
        force = bool(p.get("force", False))
        explicit_err = "\n".join(
            str(p.get(k) or "").strip()
            for k in ("error_text", "traceback", "stderr", "error")
            if str(p.get(k) or "").strip()
        )
        if explicit_err:
            img_ov = str(p.get("image_b64") or "").strip() or None
            return await self.solve_error_speculatively(
                explicit_err,
                workspace_path=ws,
                image_b64=img_ov,
                source="debug_spiral",
                force=force,
            )

        if not bool(self._config.get("visual_struggle_enabled", True)):
            return {"ok": True, "skipped": True, "reason": "visual_struggle_disabled"}

        now_m = self._clock()
        cd_s = max(30.0, float(self._config.get("visual_cooldown_s", 600.0)))
        if (now_m - self._last_visual_capture_mono) < cd_s:
            return {"ok": True, "skipped": True, "reason": "visual_cooldown"}

        blocked, b_reason = self._current_privacy_context()
        if blocked:
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": f"privacy_blackout:{b_reason}"}

        target_hwnd = p.get("target_hwnd")
        screen_ctx = await capture_error_screen_context(
            target_hwnd=int(target_hwnd) if isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool) else None,
            workspace_root=ws,
            ocr_fn=self._screen_ocr_fn,
            capture_fn=self._screen_capturer,
            privacy_check_fn=lambda t, pr: check_privacy_blackout(window_title=t, process_name=pr),
        )
        if screen_ctx.get("privacy_blocked"):
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": str(screen_ctx.get("reason") or "privacy_blackout")}
        if not screen_ctx.get("ok") or not screen_ctx.get("image_b64"):
            return {"ok": False, "skipped": True, "reason": str(screen_ctx.get("reason") or "empty_capture")}

        cap_title = str(screen_ctx.get("window_title") or "")
        cap_proc = str(screen_ctx.get("process") or "")
        b64_frame = str(screen_ctx.get("image_b64") or "")
        err_ctx = screen_ctx.get("error_context") if isinstance(screen_ctx.get("error_context"), Mapping) else {}
        screen_ctx["capture"] = None
        screen_ctx["image_b64"] = ""

        if err_ctx.get("has_error"):
            try:
                return await self.solve_error_speculatively(
                    str(screen_ctx.get("ocr_text") or ""),
                    workspace_path=ws,
                    image_b64=b64_frame,
                    source="debug_spiral",
                    force=force,
                )
            finally:
                del b64_frame

        self._last_visual_capture_mono = now_m
        _is_git, dirty_files, _porc, diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        alternations = int(p.get("alternations") or 0)

        vis_prompt = (
            "You are Kiri's visual subconscious Steward on NVIDIA Key-2 (`Nemotron 120B VL`). "
            "The user is stuck in a high-friction debug spiral. Inspect the live screen frame and workspace diff stat, "
            "identify the exact visible error/UI glitch/blocker in <= 3 crisp sentences, and state the direct fix:\n"
            f"- Window: {cap_title or 'active screen'} ({cap_proc or 'desktop'}), alternations={alternations}\n"
            f"- Workspace: {ws.name}, dirty files: {', '.join(dirty_files[:8]) or 'none'}\n"
            f"- Git diff stat:\n{diff_stat[:500] or '(none)'}"
        )
        vis_res = await self._call_subconscious_llm(
            vis_prompt,
            deep=True,
            max_tokens=360,
            image_b64=b64_frame,
        )
        del b64_frame

        if not vis_res.get("ok") or not str(vis_res.get("text") or "").strip():
            return {"ok": False, "skipped": True, "reason": str(vis_res.get("reason") or vis_res.get("error") or "vl_unavailable")}

        diagnosis = str(vis_res["text"]).strip()
        self._proactive_monitor.record_error(
            diagnosis[:240],
            source="vision",
            workspace=str(ws),
            metadata={"process": cap_proc, "window_title": cap_title},
        )
        with self._lock:
            self._stats["visual_diagnoses"] = int(self._stats.get("visual_diagnoses", 0)) + 1
        som_rescue: dict[str, Any] | None = None
        som_proposal: dict[str, Any] | None = None
        try:
            eff_hwnd = int(target_hwnd) if isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool) else None
            som_res = await self.propose_som_desktop_rescue(
                target_hwnd=eff_hwnd, window_title=cap_title, process_name=cap_proc, diagnosis=diagnosis, workspace_path=ws,
            )
            som_rescue = som_res.get("som_rescue")
            som_proposal = som_res.get("proposal")
        except Exception:
            logger.debug("Steward SoM rescue grounding failed", exc_info=True)
        prop_payload: dict[str, Any] = {
            "window_title": cap_title,
            "process": cap_proc,
            "diagnosis": diagnosis,
            "resume_prompt": f"Apply this visual struggle diagnosis in {ws.name}: {diagnosis[:300]}",
        }
        if som_rescue is not None:
            prop_payload["som_rescue"] = som_rescue
        prop, _ = self._stage_proposal(
            kind="visual_diagnosis",
            dedupe_key=f"visual:{ws}:{self._today_str()}:{int(now_m // cd_s)}",
            title=f"120B VL Visual Diagnosis ({cap_proc or ws.name})",
            summary=diagnosis[:340],
            payload=prop_payload,
            verified_value=0.86,
            flow_depth=0.30,
            ronova_context={"target_label": cap_proc or ws.name},
        )
        diag = self._bridge_diagnostic_miniapp(
            friction_kind="visual_diagnosis", target_key=f"visual:{ws.name}",
            title=f"Visual Diagnosis Console ({cap_proc or ws.name})", summary=diagnosis[:240],
            proposal=prop, process_name=cap_proc, metadata={"workspace": str(ws)},
        )
        out = {"ok": True, "diagnosis": diagnosis, "model": vis_res.get("model"), "proposal": prop, "diagnostic_miniapp": diag, "som_rescue": som_rescue, "som_proposal": som_proposal}
        self._emit("steward.visual_diagnosis.ready", out)
        return out

    async def on_user_resumed(self, idle_duration_s: float) -> dict[str, Any]:
        min_idle = float(self._config.get("handover_min_idle_s", 1800.0))
        if float(idle_duration_s) < min_idle:
            return {"ok": True, "skipped": True, "reason": "short_idle"}
        with self._lock:
            has_handover = self._handover is not None
            recent_actions = len(self._ledger)
            pending_props = sum(1 for p in self._proposals if p.get("status") == "pending")
            if not has_handover and recent_actions == 0:
                return {"ok": True, "skipped": True, "reason": "nothing_to_handover"}
            if self._handover is None:
                self._handover = {
                    "id": f"ho_{uuid.uuid4().hex[:8]}",
                    "ts": self._now_iso(),
                    "trigger": "idle_resumed",
                    "workspace": str(self._default_workspace_path()),
                    "where_you_left_off": f"Away for {int(idle_duration_s // 60)}m",
                    "ghost_shift_summary": f"Handled {recent_actions} silent action(s) while you were away.",
                    "compile_checked": 0,
                    "compile_failures": [],
                    "system_handled_count": recent_actions,
                    "pending_proposals_count": pending_props,
                    "resume_prompt": "Catch me up on what Kiri handled while I was away.",
                    "acked": False,
                }
            else:
                self._handover["system_handled_count"] = recent_actions
                self._handover["pending_proposals_count"] = pending_props
                self._handover["acked"] = False
            ho = dict(self._handover)
        self._persist()
        gate = self.evaluate_interruption("handover", verified_value=0.85, flow_depth=0.1)
        self._emit("steward.handover.ready", {"handover": ho, "gate": gate}, priority=Priority.NORMAL)
        if gate["notify"]:
            self._emit(
                "reaction.intent",
                {
                    "rule_id": "steward",
                    "category": "steward_handover",
                    "pose": "copilot",
                    "mood": "copilot",
                    "text": f"Welcome back — {ho['where_you_left_off']}. Handover ready in Command Center.",
                    "priority": int(Priority.LOW),
                    "require_breakpoint": True,
                },
            )
        return {"ok": True, "handover": ho, "notified": gate["notify"]}

    async def on_struggle_signal(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from core.vision import extract_error_context_from_text

        now_m = self._clock()
        full_err_txt = "\n".join(
            str(payload.get(k) or "").strip()
            for k in ("traceback", "error_text", "stderr", "error", "message", "output", "tool_name")
            if str(payload.get(k) or "").strip()
        )
        short_err = (
            str(payload.get("error") or payload.get("message") or payload.get("tool_name") or full_err_txt or "error")
        )[:160]
        ws_hint = str(payload.get("workspace_path") or payload.get("workspace") or "").strip()
        err_src = str(payload.get("source") or "steward").strip() or "steward"
        self._proactive_monitor.record_error(
            short_err,
            source=err_src,
            workspace=ws_hint,
            metadata={"process": str(payload.get("process") or "")},
        )
        with self._lock:
            self._error_events.append((now_m, short_err))
            while self._error_events and (now_m - self._error_events[0][0]) > 1200.0:
                self._error_events.popleft()
            count = len(self._error_events)
            recent_errs = [e[1] for e in list(self._error_events)[-4:]]
        late = _is_late_night(self._now_dt_provider())
        threshold = 2 if late else 3

        ws = self._default_workspace_path(payload.get("workspace_path") or payload.get("workspace"))
        err_ctx = extract_error_context_from_text(full_err_txt, workspace_root=ws)
        force = bool(payload.get("force", False))
        img_ov = str(payload.get("image_b64") or "").strip() or None

        if err_ctx.get("has_error"):
            cp_res: dict[str, Any] | None = None
            if count >= threshold:
                cp_res = await self.run_dirty_repo_insurance(
                    ws,
                    force=False,
                    idle_s=float(self._config.get("dirty_checkpoint_idle_s", 900.0)),
                )
            solve_res = await self.solve_error_speculatively(
                full_err_txt,
                workspace_path=ws,
                image_b64=img_ov,
                source="struggle_signal",
                force=force,
            )
            return {
                "ok": bool(solve_res.get("ok", True)),
                "triggered": True,
                "error_count": count,
                "verified": bool(solve_res.get("verified")),
                "suppressed": bool(solve_res.get("suppressed")),
                "skipped": bool(solve_res.get("skipped")),
                "reason": str(solve_res.get("reason") or ""),
                "proposal": solve_res.get("proposal"),
                "solve_result": solve_res,
                "checkpoint": cp_res,
            }

        if count < threshold:
            return {"ok": True, "triggered": False, "error_count": count}

        cp_res = await self.run_dirty_repo_insurance(
            ws,
            force=False,
            idle_s=float(self._config.get("dirty_checkpoint_idle_s", 900.0)),
        )
        solve_res = await self.solve_error_speculatively(
            "\n".join(recent_errs),
            workspace_path=ws,
            image_b64=img_ov,
            source="struggle_signal",
            force=force,
        )
        diag = self._bridge_diagnostic_miniapp(
            friction_kind="visual_diagnosis", target_key=f"error_streak:{ws.name}",
            title=f"Recurring Error Diagnostics ({ws.name})", summary=short_err,
            proposal=solve_res.get("proposal") if isinstance(solve_res.get("proposal"), dict) else None,
            metadata={"workspace": str(ws), "recent_errors": recent_errs}, force=True,
        )
        return {
            "ok": bool(solve_res.get("ok", True)),
            "triggered": True,
            "error_count": count,
            "verified": bool(solve_res.get("verified")),
            "suppressed": bool(solve_res.get("suppressed")),
            "skipped": bool(solve_res.get("skipped")),
            "reason": str(solve_res.get("reason") or ""),
            "proposal": solve_res.get("proposal"),
            "solve_result": solve_res,
            "checkpoint": cp_res,
            "diagnostic_miniapp": diag,
        }

    def on_window_changed(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        proc = str(payload.get("process") or payload.get("process_name") or payload.get("app") or "")
        title = str(payload.get("title") or payload.get("window_title") or "")
        url = str(payload.get("url") or "")
        if proc:
            self._last_process_name = proc
        if title:
            self._last_window_title = title
        if url:
            self._last_url = url
        now_m = self._clock()
        ws_sync = self.sync_active_workspace_from_window(self._last_window_title, self._last_process_name)
        synced_ws = str(ws_sync.get("workspace") or "")
        if synced_ws:
            self._proactive_monitor.record_workspace_signal(
                synced_ws,
                process=self._last_process_name,
                title=self._last_window_title,
            )
        if (now_m - self._last_regime_change_mono) < MIN_REGIME_DEBOUNCE_S:
            return {"ok": True, "debounced": True, "regime": self._current_regime, "workspace_sync": ws_sync}
        next_regime = classify_regime(self._last_process_name, self._last_window_title)
        changed = next_regime != self._current_regime
        if changed:
            self._current_regime = next_regime
            self._last_regime_change_mono = now_m
            self._persist()
            self._emit("steward.regime.changed", {"regime": next_regime, "process": self._last_process_name})
        return {"ok": True, "changed": changed, "regime": self._current_regime, "workspace_sync": ws_sync}

    # ------------------------------------------------------------------
    # Proactive OS Monitoring & Proposal Tick
    # ------------------------------------------------------------------

    def _collect_existing_signatures(self) -> tuple[list[str], list[str]]:
        skill_sigs: list[str] = []
        auto_sigs: list[str] = []
        skills_mgr = self._resolve(self._skill_manager, "skill_manager")
        if skills_mgr is not None and hasattr(skills_mgr, "list_skills"):
            try:
                for sk in skills_mgr.list_skills() or ():
                    if isinstance(sk, Mapping):
                        sig = str(sk.get("playbook_signature") or "").strip()
                        if sig:
                            skill_sigs.append(sig)
            except Exception:
                pass
        mem = self._resolve(self._memory_store, "memory_store", "memory")
        if mem is not None and hasattr(mem, "list_automations"):
            try:
                for au in mem.list_automations(enabled_only=False) or ():
                    if not isinstance(au, Mapping):
                        continue
                    cfg = au.get("trigger_config")
                    if isinstance(cfg, Mapping):
                        sig = str(cfg.get("steward_signature") or cfg.get("playbook_signature") or "").strip()
                        if sig:
                            auto_sigs.append(sig)
            except Exception:
                pass
        return skill_sigs, auto_sigs

    def proactive_tick(
        self,
        *,
        events: Sequence[WorkspaceEvent | Mapping[str, Any]] | None = None,
        workspace_path: str | Path | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Evaluate buffered workspace events, detect patterns, and stage typed Steward proposals."""
        if events:
            self._proactive_monitor.ingest_events(events)

        if not force and not bool(self._config.get("proactive_os_enabled", True)):
            return {
                "ok": True,
                "skipped": True,
                "reason": "proactive_os_disabled",
                "snapshot": None,
                "patterns": [],
                "patterns_count": 0,
                "proposals": [],
                "newly_staged_count": 0,
                "auto_synced_workspace": None,
            }

        now_m = float(self._clock())
        interval_s = max(10.0, float(self._config.get("proactive_interval_s", 300.0)))
        if not force and (now_m - self._last_proactive_tick_mono) < interval_s:
            return {
                "ok": True,
                "skipped": True,
                "reason": "proactive_interval_not_elapsed",
                "snapshot": self._proactive_monitor.last_snapshot.to_dict()
                if self._proactive_monitor.last_snapshot is not None
                else None,
                "patterns": [],
                "patterns_count": 0,
                "proposals": [],
                "newly_staged_count": 0,
                "auto_synced_workspace": None,
            }

        blocked, b_reason = self._current_privacy_context()
        if blocked:
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            return {
                "ok": False,
                "skipped": True,
                "reason": f"privacy_blackout:{b_reason}",
                "snapshot": None,
                "patterns": [],
                "patterns_count": 0,
                "proposals": [],
                "newly_staged_count": 0,
                "auto_synced_workspace": None,
            }

        eff_ws = str(workspace_path).strip() if workspace_path is not None else None
        snapshot = self._proactive_monitor.poll_workspace_signals(active_workspace=eff_ws)
        patterns = self._pattern_detector.detect(snapshot)
        skill_sigs, auto_sigs = self._collect_existing_signatures()
        min_conf = float(self._config.get("proactive_min_confidence", 0.55))
        eff_gen = (
            self._proposal_generator
            if abs(self._proposal_generator.min_confidence - min_conf) < 1e-6
            else StewardProposalGenerator(min_confidence=min_conf)
        )
        generated = eff_gen.generate(
            patterns,
            existing_skill_signatures=skill_sigs,
            existing_automation_signatures=auto_sigs,
        )

        staged_proposals: list[dict[str, Any]] = []
        newly_staged_count = 0
        auto_synced_workspace: str | None = None

        for gprop in generated:
            if (
                gprop.action_type == "workspace_sync"
                and bool(self._config.get("auto_sync_proactive_workspace", False))
                and self._state is not None
            ):
                target_ws = str(gprop.payload.get("target_workspace") or "").strip()
                if target_ws:
                    prev_ws = str(getattr(self._state, "active_workspace_path", "") or "").strip()
                    setattr(self._state, "active_workspace_path", target_ws)
                    auto_synced_workspace = target_ws
                    with self._lock:
                        self._stats["workspace_auto_syncs"] = int(self._stats.get("workspace_auto_syncs", 0)) + 1
                    self._record_ledger(
                        ring=0,
                        kind="workspace_sync",
                        title=f"Auto-synced workspace → {Path(target_ws).name or target_ws}",
                        summary=gprop.summary,
                        undoable=False,
                        metadata={
                            "workspace": target_ws,
                            "previous_workspace": prev_ws,
                            "confidence": gprop.confidence,
                            "source": "proactive_os",
                        },
                        ronova_context={"target_label": Path(target_ws).name or target_ws},
                    )
                    self._emit(
                        "steward.workspace.synced",
                        {"workspace": target_ws, "previous": prev_ws, "source": "proactive_os"},
                    )
                    continue

            prop_payload = {
                **gprop.payload,
                "confidence": float(gprop.confidence),
                "action_type": gprop.action_type,
                "pattern_type": gprop.pattern_type,
            }
            staged, created_new = self._stage_proposal(
                kind=gprop.action_type,
                dedupe_key=gprop.dedupe_key,
                title=gprop.title,
                summary=gprop.summary,
                payload=prop_payload,
                verified_value=gprop.verified_value,
                flow_depth=gprop.flow_depth,
            )
            gprop.id = str(staged.get("id") or "")
            gprop.status = str(staged.get("status") or "pending")
            staged_proposals.append(staged)
            if created_new:
                newly_staged_count += 1

        with self._lock:
            self._last_proactive_tick_mono = now_m
            self._stats["proactive_ticks_run"] = int(self._stats.get("proactive_ticks_run", 0)) + 1
            self._stats["proactive_patterns_detected"] = (
                int(self._stats.get("proactive_patterns_detected", 0)) + len(patterns)
            )
            self._stats["proactive_proposals_staged"] = (
                int(self._stats.get("proactive_proposals_staged", 0)) + newly_staged_count
            )
        self._persist()

        out: dict[str, Any] = {
            "ok": True,
            "skipped": False,
            "snapshot": snapshot.to_dict(),
            "patterns": [p.to_dict() for p in patterns],
            "patterns_count": len(patterns),
            "proposals": staged_proposals,
            "newly_staged_count": newly_staged_count,
            "auto_synced_workspace": auto_synced_workspace,
        }
        self._emit(
            "steward.proactive.tick",
            {
                "patterns_count": len(patterns),
                "newly_staged_count": newly_staged_count,
                "auto_synced_workspace": auto_synced_workspace,
            },
        )
        return out

    def _build_memory_prune_flavor(
        self,
        *,
        count: int,
        stale_days: float,
        max_importance: int,
        sample_categories: Sequence[str],
        ring: int,
        seed: str,
        tension_pruned: int = 0,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        cfg_level = _normalize_ronova_drama_level(str(self._config.get("ronova_drama_level") or "auto"), allow_auto=True)
        tier = resolve_ronova_drama_tier(
            "prune_memories", ring=ring, count=count,
            vagus_regime=self.current_vagus_regime(), error_streak=self.recent_error_streak(),
            drama_override="" if cfg_level == "auto" else cfg_level,
        )
        pj = format_ronova_memory_prune_justification(
            count=count, stale_days=stale_days, max_importance=max_importance,
            tension_pruned=tension_pruned, sample_categories=sample_categories, drama_tier=tier, reversible=True,
        )
        fl = format_ronova_action_flavor(
            "prune_memories", base_title=pj["title"], base_summary=pj["summary"], ring=ring, count=count,
            vagus_regime=self.current_vagus_regime(), error_streak=self.recent_error_streak(),
            undoable=True, seed=seed, drama_override=tier,
        )
        fl.update({k: pj[k] for k in ("justification", "machiavellian_reasoning", "undo_dialog", "summary")})
        return pj, fl

    def _execute_memory_prune_sync(
        self,
        memory_ids: Sequence[int],
        *,
        reason: str,
        stale_days: float = 30.0,
        max_importance: int = 3,
        sample_categories: Sequence[str] = (),
        ring: int = 0,
    ) -> dict[str, Any]:
        mem = self._resolve(self._memory_store, "memory_store", "memory")
        if mem is None or not hasattr(mem, "forget_memory"):
            return {"ok": False, "error": "no_memory_store"}
        now_ts = self._now_dt_provider().timestamp()
        pruned_ids: list[int] = []
        cats = [str(c) for c in sample_categories if str(c or "").strip()]
        for raw_id in memory_ids:
            try:
                mid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if hasattr(mem, "get_memory") and not cats:
                try:
                    rec = mem.get_memory(mid)
                    if rec is not None and getattr(rec, "category", ""):
                        cats.append(str(rec.category))
                except Exception:
                    pass
            try:
                if mem.forget_memory(mid, now=now_ts):
                    pruned_ids.append(mid)
            except Exception as exc:
                logger.debug("Steward failed soft-pruning memory %s: %s", mid, exc)
        if not pruned_ids:
            return {"ok": False, "error": "no_memories_pruned"}
        tension_pruned = 0
        if hasattr(mem, "prune_minor_unresolved_tensions"):
            try:
                t_res = mem.prune_minor_unresolved_tensions(threshold=0.25)
                if isinstance(t_res, Mapping):
                    tension_pruned = int(t_res.get("memories_pruned", 0)) + int(t_res.get("open_loops_pruned", 0))
            except Exception:
                logger.debug("Steward minor tension prune failed", exc_info=True)
        pj, fl = self._build_memory_prune_flavor(
            count=len(pruned_ids), stale_days=stale_days, max_importance=max_importance,
            sample_categories=cats, ring=ring, seed=f"prune:{','.join(str(i) for i in pruned_ids[:5])}",
            tension_pruned=tension_pruned,
        )
        if hasattr(mem, "log_activity"):
            try:
                mem.log_activity("memory_forget", pj["summary"], target_ids=pruned_ids, trigger_source="system", now=now_ts)
            except Exception:
                logger.debug("Steward failed logging memory_forget activity", exc_info=True)
        batch_id = f"mprune_{uuid.uuid4().hex[:8]}"
        batch_dir = self._quarantine_dir / batch_id
        batch_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "batch_id": batch_id, "kind": "memory_prune", "created_at": self._now_iso(), "reason": reason,
            "memory_ids": pruned_ids, "tension_pruned": tension_pruned, "stale_days": float(stale_days),
            "max_importance": int(max_importance), "ronova": dict(fl), "undo_dialog": pj["undo_dialog"], "undone": False,
        }
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        with self._lock:
            self._stats["memories_pruned"] = int(self._stats.get("memories_pruned", 0)) + len(pruned_ids)
        entry = self._record_ledger(
            ring=ring, kind="prune_memories", title=pj["title"], summary=pj["summary"], undoable=True,
            metadata={
                "batch_id": batch_id, "manifest_path": str(batch_dir / "manifest.json"),
                "undo_kind": "memory_prune", "memory_ids": pruned_ids, "tension_pruned": tension_pruned,
                "stale_days": float(stale_days), "max_importance": int(max_importance),
            },
            ronova_flavor=fl,
        )
        return {"ok": True, "batch_id": batch_id, "pruned_ids": pruned_ids, "tension_pruned": tension_pruned, "ronova": dict(fl), "undo_dialog": pj["undo_dialog"], "ledger_entry": entry}

    async def prune_stale_memories(
        self,
        *,
        stale_days: float | None = None,
        max_importance: int | None = None,
        max_items: int = 20,
        force_execute: bool = False,
    ) -> dict[str, Any]:
        """Identify stale low-salience memories for Ronova-flavored soft quietus (reversible)."""
        mem = self._resolve(self._memory_store, "memory_store", "memory")
        if mem is None or not hasattr(mem, "list_memories") or not hasattr(mem, "forget_memory"):
            return {"ok": True, "skipped": True, "reason": "no_memory_store"}
        now_ts = self._now_dt_provider().timestamp()
        eff_days = max(1.0, float(stale_days if stale_days is not None else self._config.get("stale_memory_age_days", 30.0)))
        eff_imp = max(1, min(10, int(max_importance if max_importance is not None else self._config.get("prune_memory_max_importance", 3))))
        min_age_s, cap = eff_days * 86400.0, max(1, int(max_items))
        candidates: list[Any] = []
        for rec in (await asyncio.to_thread(mem.list_memories, limit=200)) or ():
            if bool(getattr(rec, "pinned", False)) or bool(getattr(rec, "is_deleted", False)) or getattr(rec, "valid_to", None) is not None:
                continue
            if int(getattr(rec, "importance", 5)) > eff_imp:
                continue
            if (now_ts - max(float(getattr(rec, "last_accessed_at", 0.0)), float(getattr(rec, "created_at", 0.0)))) < min_age_s:
                continue
            candidates.append(rec)
            if len(candidates) >= cap:
                break
        if not candidates:
            return {"ok": True, "skipped": True, "reason": "no_stale_memories", "candidate_count": 0}
        cand_ids = [int(r.id) for r in candidates]
        sample_cats = sorted({str(getattr(r, "category", "")) for r in candidates if str(getattr(r, "category", "")).strip()})
        cand_dicts = [{"id": int(r.id), "category": str(getattr(r, "category", "")), "importance": int(getattr(r, "importance", 0)), "content_preview": str(getattr(r, "content", ""))[:100]} for r in candidates]
        if force_execute or bool(self._config.get("auto_prune_memories", False)):
            res = await asyncio.to_thread(
                self._execute_memory_prune_sync, cand_ids, reason="auto_prune_memories",
                stale_days=eff_days, max_importance=eff_imp, sample_categories=sample_cats, ring=0,
            )
            return {"ok": bool(res.get("ok")), "candidate_count": len(candidates), "candidates": cand_dicts, "pruned": res, "ronova": res.get("ronova")}
        pj, fl = self._build_memory_prune_flavor(
            count=len(cand_ids), stale_days=eff_days, max_importance=eff_imp,
            sample_categories=sample_cats, ring=1, seed=f"prop_prune:{','.join(str(i) for i in cand_ids[:5])}",
        )
        sig = hashlib.sha256("|".join(str(i) for i in sorted(cand_ids)).encode("utf-8")).hexdigest()[:12]
        prop, _ = self._stage_proposal(
            kind="prune_memories", dedupe_key=f"prune_mem:{sig}", title=pj["title"], summary=pj["summary"],
            payload={"memory_ids": cand_ids, "candidates": cand_dicts, "stale_days": eff_days, "max_importance": eff_imp, "sample_categories": sample_cats},
            verified_value=0.76, flow_depth=0.25, ronova_flavor=fl,
        )
        return {"ok": True, "candidate_count": len(candidates), "candidates": cand_dicts, "proposal": prop, "ronova": prop.get("payload", {}).get("ronova")}

    # ------------------------------------------------------------------
    # One-Click Windows OS Actions, Proposals, Undo & Configuration
    # ------------------------------------------------------------------

    def _format_pending_action(self, prop: Mapping[str, Any]) -> dict[str, Any]:
        kind = str(prop.get("kind") or "")
        payload = dict(prop.get("payload") or {}) if isinstance(prop.get("payload"), Mapping) else {}
        target = str(
            payload.get("path")
            or payload.get("app")
            or payload.get("key")
            or payload.get("target_workspace")
            or payload.get("target_file")
            or ""
        )
        aid = str(prop.get("id") or "")
        return {
            "action_id": aid,
            "id": aid,
            "kind": kind,
            "category": OS_ACTION_CATEGORIES.get(kind, "action"),
            "title": str(prop.get("title") or kind),
            "summary": str(prop.get("summary") or ""),
            "status": str(prop.get("status") or "pending"),
            "ts": str(prop.get("ts") or ""),
            "evi": float(prop.get("evi") or 0.0),
            "undoable": kind in UNDOABLE_STEWARD_KINDS,
            "target": target,
            "payload": payload,
        }

    def stage_os_action(
        self,
        *,
        kind: str,
        title: str,
        summary: str = "",
        payload: Mapping[str, Any] | None = None,
        dedupe_key: str = "",
        verified_value: float = 0.80,
    ) -> dict[str, Any]:
        norm_kind = str(kind or "").strip().lower()
        if norm_kind == "write_file":
            norm_kind = "write_note"
        if norm_kind not in ("open_file", "launch_app", "write_note", "toggle_setting", "workspace_sync"):
            raise ValueError(f"Unsupported OS action kind: {kind}")
        raw_payload = dict(payload or {})
        eff_key = dedupe_key or f"os:{norm_kind}:{hashlib.sha256(json.dumps(raw_payload, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:10]}"
        prop, _ = self._stage_proposal(
            kind=norm_kind,
            dedupe_key=eff_key,
            title=str(title or norm_kind),
            summary=str(summary or f"One-click steward action ({norm_kind})."),
            payload=raw_payload,
            verified_value=verified_value,
            flow_depth=0.20,
            ronova_context={"undoable": True},
        )
        return self._format_pending_action(prop)

    def list_pending_actions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._format_pending_action(p)
                for p in reversed(self._proposals)
                if p.get("status") == "pending"
            ]

    def list_recent_undoable_actions(self, *, limit: int = 8) -> list[dict[str, Any]]:
        cap = max(1, int(limit))
        out: list[dict[str, Any]] = []
        with self._lock:
            for item in reversed(self._ledger):
                meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
                if not item.get("undoable") and not meta.get("proposal_id"):
                    continue
                aid = str(item.get("id") or "")
                undone = bool(item.get("undone", False))
                out.append(
                    {
                        "action_id": aid,
                        "id": aid,
                        "proposal_id": str(meta.get("proposal_id") or ""),
                        "kind": str(item.get("kind") or ""),
                        "title": str(item.get("title") or ""),
                        "summary": str(item.get("summary") or ""),
                        "status": "undone" if undone else "executed",
                        "ts": str(item.get("ts") or ""),
                        "undoable": bool(item.get("undoable", False)),
                        "undone": undone,
                        "before_snapshot": dict(meta.get("before_snapshot") or {}) if isinstance(meta.get("before_snapshot"), Mapping) else {},
                        "after_snapshot": dict(meta.get("after_snapshot") or {}) if isinstance(meta.get("after_snapshot"), Mapping) else {},
                        "undo_dialog": str(item.get("undo_dialog") or ""),
                    }
                )
                if len(out) >= cap:
                    break
        return out

    def _is_sensitive_steward_path(self, path: Path) -> bool:
        parts_low = [p.lower() for p in path.parts]
        name_low = path.name.lower()
        if ".git" in parts_low or name_low == ".env" or name_low.startswith(".env."):
            return True
        if name_low in IMMUTABLE_STEWARD_WRITE_NAMES:
            return True
        return False

    def _execute_open_file_sync(self, payload: Mapping[str, Any], *, proposal_id: str = "") -> dict[str, Any]:
        raw_path = str(payload.get("path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "missing_file_path"}
        blocked, b_reason = check_privacy_blackout(window_title=raw_path)
        if blocked:
            return {"ok": False, "error": f"privacy_blackout:{b_reason}"}
        ws = self._default_workspace_path(payload.get("workspace"))
        cand = Path(raw_path)
        target = cand.resolve(strict=False) if cand.is_absolute() else (ws / cand).resolve(strict=False)
        if self._is_sensitive_steward_path(target):
            return {"ok": False, "error": f"protected_path:{target.name}"}
        if not target.exists():
            return {"ok": False, "error": f"file_not_found:{target}"}
        with self._lock:
            was_opened = str(target) in self._opened_files
            prev_last = self._last_opened_file
        before_snap = {"path": str(target), "exists": True, "opened": was_opened, "last_opened_file": prev_last}
        ok_open, detail = self._file_opener(target)
        if not ok_open:
            return {"ok": False, "error": detail, "before_snapshot": before_snap, "after_snapshot": dict(before_snap)}
        with self._lock:
            self._last_opened_file = str(target)
            if str(target) not in self._opened_files:
                self._opened_files.append(str(target))
        after_snap = {"path": str(target), "exists": True, "opened": True, "last_opened_file": str(target), "detail": detail}
        entry = self._record_ledger(
            ring=1,
            kind="open_file",
            title=f"Opened {target.name}",
            summary=f"Opened `{target.name}` ({detail}).",
            undoable=True,
            metadata={
                "undo_kind": "open_file",
                "proposal_id": proposal_id,
                "path": str(target),
                "was_opened_before": was_opened,
                "previous_last_opened": prev_last,
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
            },
            ronova_context={"target_label": target.name, "undoable": True},
        )
        return {"ok": True, "detail": detail, "before_snapshot": before_snap, "after_snapshot": after_snap, "ledger_entry": entry}

    def _execute_launch_app_sync(self, payload: Mapping[str, Any], *, proposal_id: str = "") -> dict[str, Any]:
        app = str(payload.get("app") or "").strip()
        raw_args = payload.get("args") or ()
        args = [str(a) for a in raw_args] if isinstance(raw_args, Sequence) and not isinstance(raw_args, (str, bytes)) else []
        if not app:
            return {"ok": False, "error": "missing_app_name"}
        blocked, b_reason = check_privacy_blackout(window_title=f"{app} {' '.join(args)}")
        if blocked:
            return {"ok": False, "error": f"privacy_blackout:{b_reason}"}
        base = Path(app).name.lower()
        if base in BLOCKED_LAUNCH_APPS or base not in SAFE_LAUNCH_APPS:
            return {"ok": False, "error": f"app_not_allowlisted:{base}"}
        before_snap = {"app": app, "args": args, "launched": False, "pid": None}
        ok_launch, pid, detail = self._app_launcher(app, args)
        if not ok_launch:
            return {"ok": False, "error": detail, "before_snapshot": before_snap, "after_snapshot": dict(before_snap)}
        after_snap = {"app": app, "args": args, "launched": True, "pid": pid, "detail": detail}
        entry = self._record_ledger(
            ring=1,
            kind="launch_app",
            title=f"Launched {base}",
            summary=f"Started `{base}` (PID {pid if pid is not None else 'n/a'}).",
            undoable=True,
            metadata={
                "undo_kind": "launch_app",
                "proposal_id": proposal_id,
                "app": app,
                "app_name": base,
                "pid": pid,
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
            },
            ronova_context={"target_label": base, "undoable": True},
        )
        return {"ok": True, "pid": pid, "detail": detail, "before_snapshot": before_snap, "after_snapshot": after_snap, "ledger_entry": entry}

    def _execute_write_note_sync(self, payload: Mapping[str, Any], *, proposal_id: str = "") -> dict[str, Any]:
        raw_path = str(payload.get("path") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "missing_note_path"}
        blocked, b_reason = check_privacy_blackout(window_title=raw_path)
        if blocked:
            return {"ok": False, "error": f"privacy_blackout:{b_reason}"}
        ws = self._default_workspace_path(payload.get("workspace"))
        cand = Path(raw_path)
        target = cand.resolve(strict=False) if cand.is_absolute() else (ws / cand).resolve(strict=False)
        try:
            rel = target.relative_to(ws)
        except ValueError:
            return {"ok": False, "error": "note_target_escapes_workspace"}
        if target.is_symlink() or self._is_sensitive_steward_path(target):
            return {"ok": False, "error": f"protected_path:{target.name}"}
        content = str(payload.get("content") or "")
        mode = str(payload.get("mode") or "overwrite").strip().lower()
        existed_before = target.is_file()
        backup_path_str = ""
        orig_bytes = b""
        if existed_before:
            orig_bytes = target.read_bytes()
            backup_dir = self._quarantine_dir / f"note_{uuid.uuid4().hex[:8]}"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_file = backup_dir / "before.bin"
            backup_file.write_bytes(orig_bytes)
            backup_path_str = str(backup_file)
            before_snap: dict[str, Any] = {
                "path": str(target),
                "existed": True,
                "size_bytes": len(orig_bytes),
                "sha256": hashlib.sha256(orig_bytes).hexdigest(),
                "content_preview": orig_bytes.decode("utf-8", errors="replace")[:160],
            }
        else:
            before_snap = {"path": str(target), "existed": False, "size_bytes": 0, "sha256": None, "content_preview": ""}
        new_text = (orig_bytes.decode("utf-8", errors="replace") + content) if (mode == "append" and existed_before) else content
        new_bytes = new_text.encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.steward.tmp")
        tmp_file.write_bytes(new_bytes)
        os.replace(tmp_file, target)
        after_snap = {
            "path": str(target),
            "existed": True,
            "size_bytes": len(new_bytes),
            "sha256": hashlib.sha256(new_bytes).hexdigest(),
            "content_preview": new_text[:160],
        }
        entry = self._record_ledger(
            ring=1,
            kind="write_note",
            title=f"Wrote note {rel.as_posix()}",
            summary=f"{'Appended to' if mode == 'append' and existed_before else 'Wrote'} `{rel.as_posix()}` ({len(new_bytes)} bytes). Undo restores prior state.",
            undoable=True,
            metadata={
                "undo_kind": "write_note",
                "proposal_id": proposal_id,
                "target_path": str(target),
                "existed_before": existed_before,
                "backup_path": backup_path_str,
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
            },
            ronova_context={"target_label": rel.as_posix(), "undoable": True},
        )
        return {"ok": True, "path": str(target), "before_snapshot": before_snap, "after_snapshot": after_snap, "ledger_entry": entry}

    def _execute_toggle_setting_sync(self, payload: Mapping[str, Any], *, proposal_id: str = "") -> dict[str, Any]:
        key = str(payload.get("key") or "").strip()
        if not key:
            return {"ok": False, "error": "missing_setting_key"}
        target_scope = str(payload.get("target") or "").strip().lower()
        if target_scope == "runtime_state" or (not target_scope and key in TOGGLEABLE_STATE_KEYS):
            if key not in TOGGLEABLE_STATE_KEYS:
                return {"ok": False, "error": f"setting_not_toggleable:{key}"}
            if self._state is None:
                return {"ok": False, "error": "runtime_state_unavailable"}
            old_val = bool(getattr(self._state, key, False))
            new_val = bool(payload["value"]) if "value" in payload and payload.get("value") is not None else (not old_val)
            setattr(self._state, key, new_val)
            resolved_scope = "runtime_state"
        else:
            if key not in TOGGLEABLE_CONFIG_KEYS:
                return {"ok": False, "error": f"setting_not_toggleable:{key}"}
            with self._lock:
                old_val = bool(self._config.get(key, False))
                new_val = bool(payload["value"]) if "value" in payload and payload.get("value") is not None else (not old_val)
                self._config[key] = new_val
            self._persist()
            self._emit("steward.config.updated", {"config": dict(self._config)})
            resolved_scope = "steward_config"
        before_snap = {"target": resolved_scope, "key": key, "value": old_val}
        after_snap = {"target": resolved_scope, "key": key, "value": new_val}
        entry = self._record_ledger(
            ring=1,
            kind="toggle_setting",
            title=f"Toggled {key} → {'ON' if new_val else 'OFF'}",
            summary=f"Changed `{key}` from {old_val} to {new_val} ({resolved_scope}).",
            undoable=True,
            metadata={
                "undo_kind": "toggle_setting",
                "proposal_id": proposal_id,
                "target": resolved_scope,
                "key": key,
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
            },
            ronova_context={"target_label": key, "undoable": True},
        )
        return {"ok": True, "key": key, "target": resolved_scope, "value": new_val, "before_snapshot": before_snap, "after_snapshot": after_snap, "ledger_entry": entry}

    async def execute_action(self, action_id: str) -> dict[str, Any]:
        """Execute a pending steward action and return before/after snapshots."""
        aid = str(action_id or "").strip()
        with self._lock:
            prop = next((p for p in self._proposals if p.get("id") == aid), None)
            if prop is None:
                return {"ok": False, "error": f"Action not found: {aid}", "action_id": aid, "before_snapshot": {}, "after_snapshot": {}}
            if prop.get("status") != "pending":
                return {"ok": False, "error": f"Action already {prop.get('status')}", "action_id": aid, "before_snapshot": {}, "after_snapshot": {}}
            default_before = {"status": str(prop.get("status") or "pending"), "kind": str(prop.get("kind") or "")}
        ap = await self.approve_proposal(aid)
        if not ap.get("ok"):
            return {
                "ok": False,
                "error": str(ap.get("error") or "execute_failed"),
                "action_id": aid,
                "before_snapshot": ap.get("before_snapshot") or default_before,
                "after_snapshot": ap.get("after_snapshot") or default_before,
            }
        res = ap.get("result") if isinstance(ap.get("result"), Mapping) else {}
        before_snap = dict(res.get("before_snapshot") or default_before)
        after_snap = dict(res.get("after_snapshot") or {"status": "approved", "kind": str((ap.get("proposal") or {}).get("kind") or "")})
        ledger_entry = res.get("ledger_entry") if isinstance(res.get("ledger_entry"), Mapping) else {}
        ledger_action_id = str(ledger_entry.get("id") or "")
        if ledger_action_id:
            updated = False
            with self._lock:
                for item in self._ledger:
                    if item.get("id") == ledger_action_id:
                        meta = item.setdefault("metadata", {})
                        if isinstance(meta, dict):
                            if not meta.get("proposal_id"):
                                meta["proposal_id"] = aid
                                updated = True
                            if "before_snapshot" not in meta:
                                meta["before_snapshot"] = dict(before_snap)
                                updated = True
                            if "after_snapshot" not in meta:
                                meta["after_snapshot"] = dict(after_snap)
                                updated = True
                        break
            if updated:
                self._persist()
        out_prop = ap.get("proposal") if isinstance(ap.get("proposal"), Mapping) else {}
        return {
            "ok": True,
            "action_id": aid,
            "ledger_action_id": ledger_action_id or aid,
            "kind": str(out_prop.get("kind") or ""),
            "title": str(out_prop.get("title") or ""),
            "undoable": bool(ledger_entry.get("undoable", False)),
            "before_snapshot": before_snap,
            "after_snapshot": after_snap,
            "ledger_entry": dict(ledger_entry),
            "proposal": dict(out_prop),
            "result": dict(res),
        }

    async def approve_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            prop = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if prop is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            if prop.get("status") != "pending":
                return {"ok": False, "error": f"Proposal already {prop.get('status')}"}
            kind = str(prop.get("kind") or "")
            payload = dict(prop.get("payload") or {})

        action_res: dict[str, Any]
        if kind == "quarantine_clutter":
            files = [Path(str(c["path"])) for c in (payload.get("files") or []) if isinstance(c, Mapping) and c.get("path")]
            action_res = await asyncio.to_thread(self._quarantine_files, files, reason=f"approved_proposal:{proposal_id}")
        elif kind == "triage_downloads":
            moves = [m for m in (payload.get("moves") or []) if isinstance(m, Mapping)]
            action_res = await asyncio.to_thread(self._triage_files_sync, moves, reason=f"approved_proposal:{proposal_id}")
        elif kind == "prune_memories":
            mem_ids = [int(i) for i in (payload.get("memory_ids") or []) if isinstance(i, int) or str(i).isdigit()]
            action_res = await asyncio.to_thread(
                self._execute_memory_prune_sync,
                mem_ids,
                reason=f"approved_proposal:{proposal_id}",
                stale_days=float(payload.get("stale_days", self._config.get("stale_memory_age_days", 30.0))),
                max_importance=int(payload.get("max_importance", self._config.get("prune_memory_max_importance", 3))),
                sample_categories=list(payload.get("sample_categories") or ()),
                ring=1,
            )
        elif kind == "apply_shadow_patch":
            action_res = await asyncio.to_thread(
                self._apply_verified_shadow_patch_sync,
                payload,
                ring=1,
                proposal_id=proposal_id,
            )
        elif kind == "reap_process":
            pid = int(payload.get("pid") or 0)
            name = str(payload.get("name") or "")
            ok_kill, detail = await asyncio.to_thread(self._process_killer, pid, name)
            if ok_kill:
                with self._lock:
                    self._stats["processes_reaped"] = int(self._stats.get("processes_reaped", 0)) + 1
                self._record_ledger(
                    ring=1,
                    kind="reap_process",
                    title=f"Terminated {name} (PID {pid})",
                    summary=f"Approved by user ({detail}).",
                    undoable=False,
                    metadata={"pid": pid, "name": name, "proposal_id": proposal_id},
                    ronova_context={"target_label": f"{name} (PID {pid})", "ram_percent": float(payload.get("ram_percent", 0.0))},
                )
            action_res = {"ok": ok_kill, "detail": detail, "pid": pid, "name": name}
        elif kind == "skill_crystallization":
            skills_mgr = self._resolve(self._skill_manager, "skill_manager")
            if skills_mgr is None or not hasattr(skills_mgr, "crystallize_from_pattern"):
                entry = self._record_ledger(
                    ring=1,
                    kind="skill_crystallization",
                    title=f"Approved skill proposal (deferred): {prop.get('title') or 'skill'}",
                    summary="No SkillManager attached; recorded approval for manual crystallization.",
                    undoable=False,
                    metadata={"proposal_id": proposal_id, "deferred": True},
                )
                action_res = {"ok": True, "deferred": True, "ledger_entry": entry}
            else:
                c_res = await asyncio.to_thread(
                    skills_mgr.crystallize_from_pattern,
                    name=str(payload.get("skill_name") or prop.get("title") or "Workflow Skill"),
                    description=str(payload.get("description") or prop.get("summary") or ""),
                    steps=list(payload.get("steps") or ()),
                    triggers=list(payload.get("triggers") or ()),
                    source="steward",
                    playbook_signature=str(payload.get("playbook_signature") or ""),
                    shortcut=True,
                )
                if not c_res.get("ok"):
                    return {"ok": False, "error": str(c_res.get("error") or "skill_crystallization_failed"), "validation": c_res.get("validation")}
                skill_obj = c_res.get("skill") if isinstance(c_res.get("skill"), Mapping) else {}
                slug = str(skill_obj.get("slug") or "")
                auto_id: int | None = None
                auto_eng = self._resolve(self._automation_engine, "automation_engine")
                mem = self._resolve(self._memory_store, "memory_store", "memory")
                if slug and auto_eng is not None and hasattr(auto_eng, "upsert_skill_shortcut"):
                    sc_res = await auto_eng.upsert_skill_shortcut(
                        slug,
                        name=str(skill_obj.get("shortcut_label") or skill_obj.get("name") or slug),
                        action_prompt=str(skill_obj.get("run_prompt") or f"Run skill /{slug}"),
                        description=str(skill_obj.get("description") or ""),
                        triggers=list(skill_obj.get("triggers") or ()),
                        playbook_signature=str(payload.get("playbook_signature") or ""),
                    )
                    if isinstance(sc_res, Mapping) and sc_res.get("ok"):
                        auto_id = sc_res.get("automation_id")
                elif slug and mem is not None and hasattr(mem, "list_automations") and hasattr(mem, "create_automation"):
                    from core.automations import upsert_skill_shortcut_record

                    au_item, _au_created = await asyncio.to_thread(
                        upsert_skill_shortcut_record,
                        mem,
                        slug,
                        name=str(skill_obj.get("shortcut_label") or skill_obj.get("name") or slug),
                        action_prompt=str(skill_obj.get("run_prompt") or f"Run skill /{slug}"),
                        description=str(skill_obj.get("description") or ""),
                        triggers=list(skill_obj.get("triggers") or ()),
                        playbook_signature=str(payload.get("playbook_signature") or ""),
                    )
                    if isinstance(au_item, Mapping) and isinstance(au_item.get("id"), int):
                        auto_id = int(au_item["id"])
                with self._lock:
                    if c_res.get("created", False):
                        self._stats["skills_crystallized"] = int(self._stats.get("skills_crystallized", 0)) + 1
                entry = self._record_ledger(
                    ring=1,
                    kind="skill_crystallization",
                    title=f"Crystallized skill /{slug}",
                    summary=f"Created validated SKILL.md from repeated workflow ({payload.get('occurrences', 0)}x).",
                    undoable=False,
                    metadata={"proposal_id": proposal_id, "slug": slug, "automation_id": auto_id, "created": bool(c_res.get("created"))},
                    ronova_context={"target_label": f"/{slug}"},
                )
                action_res = {"ok": True, "slug": slug, "created": bool(c_res.get("created")), "automation_id": auto_id, "ledger_entry": entry}
        elif kind == "automation_suggestion":
            auto_eng = self._resolve(self._automation_engine, "automation_engine")
            mem = self._resolve(self._memory_store, "memory_store", "memory")
            a_name = str(payload.get("automation_name") or prop.get("title") or "Steward Automation")
            a_trig = str(payload.get("trigger_type") or "manual")
            a_cfg = dict(payload.get("trigger_config") or {})
            a_prompt = str(payload.get("action_prompt") or prop.get("summary") or "")
            a_sig = str(payload.get("dedupe_signature") or "")
            handled_auto = False
            au_id: Any = None
            au_created = False
            if auto_eng is not None and hasattr(auto_eng, "upsert_proactive_automation"):
                au_res = await auto_eng.upsert_proactive_automation(
                    name=a_name,
                    trigger_type=a_trig,
                    trigger_config=a_cfg,
                    action_prompt=a_prompt,
                    dedupe_signature=a_sig,
                    source="steward",
                    enabled=True,
                )
                if not au_res.get("ok"):
                    return au_res
                au_id = au_res.get("automation_id")
                au_created = bool(au_res.get("created", False))
                handled_auto = True
            elif mem is not None and hasattr(mem, "list_automations") and hasattr(mem, "create_automation"):
                from core.automations import upsert_proactive_automation_record

                try:
                    au_item, au_created = await asyncio.to_thread(
                        upsert_proactive_automation_record,
                        mem,
                        name=a_name,
                        trigger_type=a_trig,
                        trigger_config=a_cfg,
                        action_prompt=a_prompt,
                        dedupe_signature=a_sig,
                        source="steward",
                        enabled=True,
                    )
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                au_id = au_item.get("id") if isinstance(au_item, Mapping) else None
                handled_auto = True
            else:
                entry = self._record_ledger(
                    ring=1,
                    kind="automation_suggestion",
                    title=f"Approved automation (deferred): {a_name[:72]}",
                    summary="No AutomationEngine or MemoryStore attached; recorded approval.",
                    undoable=False,
                    metadata={"proposal_id": proposal_id, "deferred": True},
                )
                action_res = {"ok": True, "deferred": True, "ledger_entry": entry}
            if handled_auto:
                with self._lock:
                    self._stats["automations_suggested_approved"] = int(
                        self._stats.get("automations_suggested_approved", 0)
                    ) + 1
                entry = self._record_ledger(
                    ring=1,
                    kind="automation_suggestion",
                    title=f"Registered automation: {a_name[:72]}",
                    summary=f"Saved proactive {a_trig} automation (#{au_id}).",
                    undoable=False,
                    metadata={"proposal_id": proposal_id, "automation_id": au_id, "trigger_type": a_trig, "created": au_created},
                    ronova_context={"target_label": a_name[:48]},
                )
                action_res = {"ok": True, "automation_id": au_id, "created": au_created, "ledger_entry": entry}
        elif kind == "open_file":
            action_res = await asyncio.to_thread(self._execute_open_file_sync, payload, proposal_id=proposal_id)
        elif kind == "launch_app":
            action_res = await asyncio.to_thread(self._execute_launch_app_sync, payload, proposal_id=proposal_id)
        elif kind in ("write_note", "write_file"):
            action_res = await asyncio.to_thread(self._execute_write_note_sync, payload, proposal_id=proposal_id)
        elif kind == "toggle_setting":
            action_res = await asyncio.to_thread(self._execute_toggle_setting_sync, payload, proposal_id=proposal_id)
        elif kind == "workspace_sync":
            target_ws = str(payload.get("target_workspace") or "").strip()
            if not target_ws:
                return {"ok": False, "error": "missing_target_workspace"}
            blocked, b_reason = check_privacy_blackout(window_title=target_ws)
            if blocked:
                return {"ok": False, "error": f"privacy_blackout:{b_reason}"}
            prev_ws = str(getattr(self._state, "active_workspace_path", "") or "").strip() if self._state is not None else ""
            if self._state is not None:
                setattr(self._state, "active_workspace_path", target_ws)
            with self._lock:
                self._stats["workspace_auto_syncs"] = int(self._stats.get("workspace_auto_syncs", 0)) + 1
            before_snap = {"workspace": prev_ws}
            after_snap = {"workspace": target_ws}
            entry = self._record_ledger(
                ring=1,
                kind="workspace_sync",
                title=f"Synced workspace → {Path(target_ws).name or target_ws}",
                summary=f"Approved proactive switch from '{prev_ws or 'unset'}' to '{target_ws}'.",
                undoable=True,
                metadata={
                    "undo_kind": "workspace_sync",
                    "proposal_id": proposal_id,
                    "workspace": target_ws,
                    "previous_workspace": prev_ws,
                    "before_snapshot": before_snap,
                    "after_snapshot": after_snap,
                },
                ronova_context={"target_label": Path(target_ws).name or target_ws, "undoable": True},
            )
            self._emit("steward.workspace.synced", {"workspace": target_ws, "previous": prev_ws, "source": "proactive_os"})
            action_res = {
                "ok": True,
                "workspace": target_ws,
                "previous": prev_ws,
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
                "ledger_entry": entry,
            }
        elif kind in ("som_desktop_rescue", "visual_diagnosis") and isinstance(payload.get("som_rescue"), Mapping) and isinstance(payload["som_rescue"].get("one_click_action"), Mapping):
            som_synapse = win32_window_steward_synapse.attach_som_rescue_hooks(self)
            action_res = await som_synapse.execute_rescue_target(payload["som_rescue"])
            if action_res.get("ok"):
                with self._lock:
                    self._stats["som_rescues_executed"] = int(self._stats.get("som_rescues_executed", 0)) + 1
                entry = self._record_ledger(
                    ring=1,
                    kind="som_desktop_rescue",
                    title=f"SoM Rescue Click: {action_res.get('target_name') or 'target'}",
                    summary=f"Executed 1-click grounded SoM #{action_res.get('som_id')} rescue at ({action_res.get('x')}, {action_res.get('y')}).",
                    undoable=False,
                    metadata={"proposal_id": proposal_id, "som_id": action_res.get("som_id"), "x": action_res.get("x"), "y": action_res.get("y"), "hwnd": action_res.get("hwnd")},
                    ronova_context={"target_label": str(action_res.get("target_name") or payload.get("process") or "desktop")},
                )
                action_res["ledger_entry"] = entry
        else:
            action_res = {"ok": True, "acknowledged": True, "kind": kind}

        if not action_res.get("ok"):
            return action_res

        with self._lock:
            prop["status"] = "approved"
            prop["resolved_at"] = self._now_iso()
            self._stats["proposals_approved"] = int(self._stats.get("proposals_approved", 0)) + 1
        self.record_proposal_feedback(proposal_id, accepted=True)
        self._emit("steward.proposal.resolved", {"id": proposal_id, "status": "approved", "result": action_res})
        return {"ok": True, "proposal": dict(prop), "result": action_res}

    def dismiss_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            prop = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if prop is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            if prop.get("status") != "pending":
                return {"ok": False, "error": f"Proposal already {prop.get('status')}"}
            prop["status"] = "dismissed"
            prop["resolved_at"] = self._now_iso()
            self._stats["proposals_dismissed"] = int(self._stats.get("proposals_dismissed", 0)) + 1
            prop_kind = str(prop.get("kind") or "generic")
        fb = self.record_proposal_feedback(proposal_id, accepted=False)
        next_tau = float(fb.get("threshold") or DEFAULT_THRESHOLD)
        ronova_verdict = ""
        if bool(self._config.get("ronova_flavor_enabled", True)):
            ronova_verdict = (
                f"Ronova notes your refusal and raises the interruption threshold for {prop_kind} "
                f"to {next_tau:.2f}; she will save her blade for higher leverage."
            )
            with self._lock:
                prop["ronova_verdict"] = ronova_verdict
            self._persist()
        out: dict[str, Any] = {"ok": True, "proposal": dict(prop), "threshold": fb.get("threshold")}
        if ronova_verdict:
            out["ronova_verdict"] = ronova_verdict
        self._emit("steward.proposal.resolved", {"id": proposal_id, "status": "dismissed", "threshold": fb.get("threshold"), "ronova_verdict": ronova_verdict})
        return out

    async def undo_action(self, action_id: str) -> dict[str, Any]:
        with self._lock:
            item = next((a for a in self._ledger if a.get("id") == action_id), None)
            if item is None:
                item = next(
                    (
                        a
                        for a in reversed(self._ledger)
                        if isinstance(a.get("metadata"), Mapping)
                        and str(a["metadata"].get("proposal_id") or "") == action_id
                    ),
                    None,
                )
            if item is None:
                return {"ok": False, "error": f"Action not found: {action_id}"}
            if not item.get("undoable"):
                return {"ok": False, "error": "This action is not undoable"}
            if item.get("undone"):
                return {"ok": False, "error": "Action was already undone"}
            ledger_id = str(item.get("id") or action_id)
            meta = dict(item.get("metadata") or {})
            item_kind = str(item.get("kind") or "")
            undo_kind = str(meta.get("undo_kind") or "")
            drama_tier = str(item.get("drama_tier") or "imperious")
            manifest_path = Path(str(meta.get("manifest_path") or ""))

        if undo_kind in ("write_note", "toggle_setting", "launch_app", "open_file", "workspace_sync"):
            before_snap = dict(meta.get("before_snapshot") or {}) if isinstance(meta.get("before_snapshot"), Mapping) else {}
            after_snap = dict(meta.get("after_snapshot") or {}) if isinstance(meta.get("after_snapshot"), Mapping) else {}
            restored_labels: list[str] = []
            target_lbl = ""
            if undo_kind == "write_note":
                target_path = Path(str(meta.get("target_path") or ""))
                target_lbl = target_path.name
                if bool(meta.get("existed_before", False)):
                    backup_p = Path(str(meta.get("backup_path") or ""))
                    if not backup_p.is_file():
                        return {"ok": False, "error": f"Note backup missing: {backup_p}"}

                    def _restore_note_bytes() -> None:
                        data = backup_p.read_bytes()
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp_f = target_path.with_name(f".{target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.undo.tmp")
                        tmp_f.write_bytes(data)
                        os.replace(tmp_f, target_path)

                    await asyncio.to_thread(_restore_note_bytes)
                else:
                    await asyncio.to_thread(lambda: target_path.unlink(missing_ok=True))
                restored_labels = [str(target_path)]
            elif undo_kind == "toggle_setting":
                key = str(meta.get("key") or "")
                target_lbl = key
                prev_val = bool(before_snap.get("value", False))
                if str(meta.get("target") or "") == "runtime_state":
                    if self._state is None:
                        return {"ok": False, "error": "runtime_state_unavailable"}
                    setattr(self._state, key, prev_val)
                else:
                    with self._lock:
                        self._config[key] = prev_val
                    self._persist()
                    self._emit("steward.config.updated", {"config": dict(self._config)})
                restored_labels = [f"{key}={prev_val}"]
            elif undo_kind == "launch_app":
                app_name = str(meta.get("app_name") or meta.get("app") or "")
                pid = meta.get("pid")
                target_lbl = app_name or f"PID {pid}"
                if isinstance(pid, int) and pid > 0 and app_name.lower() not in PROTECTED_PROCESS_NAMES:
                    ok_kill, detail = await asyncio.to_thread(self._process_killer, pid, app_name)
                    if not ok_kill:
                        return {"ok": False, "error": f"undo_launch_failed:{detail}"}
                    restored_labels = [f"terminated:{app_name}:{pid}"]
                else:
                    restored_labels = [f"cleared:{app_name}"]
            elif undo_kind == "open_file":
                opened_path = str(meta.get("path") or "")
                target_lbl = Path(opened_path).name if opened_path else "file"
                with self._lock:
                    self._last_opened_file = str(meta.get("previous_last_opened") or "")
                    if not bool(meta.get("was_opened_before", False)) and opened_path in self._opened_files:
                        self._opened_files.remove(opened_path)
                restored_labels = [opened_path] if opened_path else []
            elif undo_kind == "workspace_sync":
                prev_ws = str(before_snap.get("workspace") or meta.get("previous_workspace") or "")
                target_lbl = Path(prev_ws).name if prev_ws else "unset"
                if self._state is not None:
                    setattr(self._state, "active_workspace_path", prev_ws)
                restored_labels = [prev_ws]

            undo_dialog = format_ronova_undo_dialog(
                item_kind,
                restored_count=len(restored_labels),
                target_label=target_lbl,
                drama_tier=drama_tier,
            )
            with self._lock:
                item["undone"] = True
                item["undone_at"] = self._now_iso()
                item["undo_dialog"] = undo_dialog
                self._stats["actions_undone"] = int(self._stats.get("actions_undone", 0)) + 1
            self._persist()
            out_payload = {
                "ok": True,
                "action_id": ledger_id,
                "proposal_id": str(meta.get("proposal_id") or ""),
                "restored": restored_labels,
                "before_snapshot": after_snap,
                "after_snapshot": before_snap,
                "undo_dialog": undo_dialog,
                "ronova_verdict": undo_dialog,
            }
            self._emit("steward.action.undone", out_payload)
            return out_payload

        if not manifest_path.is_file():
            return {"ok": False, "error": f"Quarantine manifest missing: {manifest_path}"}

        manifest = await asyncio.to_thread(lambda: json.loads(manifest_path.read_text(encoding="utf-8")))
        if meta.get("undo_kind") == "memory_prune" or manifest.get("kind") == "memory_prune":
            mem = self._resolve(self._memory_store, "memory_store", "memory")
            if mem is None or not hasattr(mem, "restore_memory"):
                return {"ok": False, "error": "MemoryStore unavailable for resurrection"}
            raw_ids = [int(i) for i in (manifest.get("memory_ids") or meta.get("memory_ids") or []) if isinstance(i, int) or str(i).isdigit()]

            def _restore_memories_sync() -> list[int]:
                restored_ids: list[int] = []
                for mid in raw_ids:
                    try:
                        if mem.restore_memory(mid):
                            restored_ids.append(mid)
                    except Exception:
                        logger.debug("Failed restoring memory %s", mid, exc_info=True)
                manifest["undone"] = True
                manifest["undone_at"] = self._now_iso()
                _write_json_atomic(manifest_path, manifest)
                return restored_ids

            restored_mids = await asyncio.to_thread(_restore_memories_sync)
            undo_dialog = format_ronova_undo_dialog(
                "prune_memories",
                restored_count=len(restored_mids),
                drama_tier=drama_tier,
            )
            if hasattr(mem, "log_activity") and restored_mids:
                try:
                    mem.log_activity(
                        "memory_restore",
                        undo_dialog,
                        target_ids=restored_mids,
                        trigger_source="system",
                    )
                except Exception:
                    logger.debug("Steward failed logging memory_restore activity", exc_info=True)
            restored_labels = [f"memory:{m}" for m in restored_mids]
            with self._lock:
                item["undone"] = True
                item["undone_at"] = self._now_iso()
                item["undo_dialog"] = undo_dialog
                self._stats["actions_undone"] = int(self._stats.get("actions_undone", 0)) + 1
            self._persist()
            self._emit(
                "steward.action.undone",
                {
                    "action_id": action_id,
                    "restored": restored_labels,
                    "restored_memory_ids": restored_mids,
                    "undo_dialog": undo_dialog,
                    "ronova_verdict": undo_dialog,
                },
            )
            return {
                "ok": True,
                "action_id": action_id,
                "restored": restored_labels,
                "restored_memory_ids": restored_mids,
                "undo_dialog": undo_dialog,
                "ronova_verdict": undo_dialog,
            }

        def _restore_sync() -> list[str]:
            restored: list[str] = []
            for entry in manifest.get("items") or []:
                q_path = Path(str(entry.get("quarantined_path") or ""))
                orig_path = Path(str(entry.get("original_path") or ""))
                if not q_path.is_file():
                    continue
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(q_path), str(orig_path))
                restored.append(str(orig_path))
            manifest["undone"] = True
            manifest["undone_at"] = self._now_iso()
            _write_json_atomic(manifest_path, manifest)
            return restored

        restored_paths = await asyncio.to_thread(_restore_sync)
        target_lbl = str(meta.get("target_file") or "")
        undo_dialog = format_ronova_undo_dialog(
            item_kind,
            restored_count=len(restored_paths),
            target_label=target_lbl,
            drama_tier=drama_tier,
        )
        with self._lock:
            item["undone"] = True
            item["undone_at"] = self._now_iso()
            item["undo_dialog"] = undo_dialog
            self._stats["actions_undone"] = int(self._stats.get("actions_undone", 0)) + 1
        self._persist()
        self._emit(
            "steward.action.undone",
            {
                "action_id": action_id,
                "restored": restored_paths,
                "undo_dialog": undo_dialog,
                "ronova_verdict": undo_dialog,
            },
        )
        return {
            "ok": True,
            "action_id": action_id,
            "restored": restored_paths,
            "undo_dialog": undo_dialog,
            "ronova_verdict": undo_dialog,
        }

    def ack_handover(self) -> dict[str, Any]:
        with self._lock:
            if self._handover is None:
                return {"ok": True, "handover": None}
            self._handover["acked"] = True
            self._handover["acked_at"] = self._now_iso()
            ho = dict(self._handover)
        self._persist()
        self._emit("steward.handover.acked", {"handover": ho})
        return {"ok": True, "handover": ho}

    async def run_sweep(
        self,
        *,
        kind: str = "all",
        workspace_path: str | None = None,
        error_text: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        k = str(kind or "all").strip().lower()
        if self._running_sweep and not force:
            return {"ok": True, "skipped": True, "reason": "sweep_already_running"}
        self._running_sweep = True
        results: dict[str, Any] = {}
        try:
            if k in ("all", "repo", "checkpoint"):
                results["repo_insurance"] = await self.run_dirty_repo_insurance(workspace_path, force=force)
            if k in ("all", "downloads", "temp"):
                results["downloads"] = await self.scan_downloads_and_temp()
            if k in ("all", "downloads", "triage"):
                results["downloads_triage"] = await self.triage_downloads_by_category()
            if k in ("all", "system", "pressure"):
                results["system_pressure"] = await self.inspect_system_pressure()
            if k in ("all", "system", "dev_logs", "logs"):
                results["dev_logs"] = await self.inspect_dev_logs(workspace_path=workspace_path)
            if k in ("all", "system", "dev_logs", "logs", "dev_wingman", "wingman"):
                results["dev_wingman"] = await self.inspect_dev_wingman(
                    workspace_path=workspace_path,
                    crashes=(results.get("dev_logs") or {}).get("crashes"),
                    error_text=error_text,
                    force=force,
                )
            if k in ("memory", "memories", "prune_memories") or (
                k == "all" and self._resolve(self._memory_store, "memory_store", "memory") is not None
            ):
                results["memory_prune"] = await self.prune_stale_memories()
            if k in ("all", "twin"):
                twin = self._resolve(self._user_twin, "user_twin")
                if twin is not None and hasattr(twin, "distill_behavioral_profile"):
                    now_m = self._clock()
                    if force or (now_m - self._last_twin_distill_mono) >= 21600.0:
                        self._last_twin_distill_mono = now_m
                        results["user_twin_distill"] = await twin.distill_behavioral_profile(
                            recall_engine=self._resolve(self._recall_engine, "recall_engine"),
                            memory_store=self._resolve(self._memory_store, "memory_store", "memory"),
                            steward_engine=self,
                        )
            if k in ("speculative_solve", "speculative"):
                results["speculative_solve"] = await self.solve_error_speculatively(
                    error_text=error_text,
                    workspace_path=workspace_path,
                    source="manual_sweep",
                    force=force,
                )
            if k in ("ghost_shift", "ghost") or (k == "all" and force and bool(self._config.get("ghost_shift_enabled", True))):
                results["ghost_shift"] = await self.run_ghost_shift(workspace_path, trigger="manual_sweep", force=force)
            if k in ("all", "proactive", "proactive_os"):
                results["proactive_os"] = self.proactive_tick(workspace_path=workspace_path, force=force)
            return {"ok": True, "kind": k, "results": results, "status": self.get_status()}
        finally:
            self._running_sweep = False

    def configure(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            for k in (
                "enabled",
                "auto_quarantine_temp",
                "auto_reap_orphans",
                "auto_sync_workspace",
                "auto_triage_downloads",
                "dev_port_medic_enabled",
                "dev_log_tailer_enabled",
                "dev_wingman_enabled",
                "ghost_shift_enabled",
                "auto_apply_verified_patches",
                "speculative_solver_enabled",
                "visual_struggle_enabled",
                "proactive_os_enabled",
                "auto_sync_proactive_workspace",
                "ronova_flavor_enabled",
                "auto_prune_memories",
            ):
                if k in kwargs and kwargs[k] is not None:
                    self._config[k] = bool(kwargs[k])
            if "ronova_drama_level" in kwargs and kwargs["ronova_drama_level"] is not None:
                self._config["ronova_drama_level"] = _normalize_ronova_drama_level(
                    str(kwargs["ronova_drama_level"]),
                    allow_auto=True,
                )
            if "stale_memory_age_days" in kwargs and kwargs["stale_memory_age_days"] is not None:
                self._config["stale_memory_age_days"] = max(1.0, float(kwargs["stale_memory_age_days"]))
            if "prune_memory_max_importance" in kwargs and kwargs["prune_memory_max_importance"] is not None:
                self._config["prune_memory_max_importance"] = max(
                    1, min(10, int(kwargs["prune_memory_max_importance"]))
                )
            if "speculative_solver_cooldown_s" in kwargs and kwargs["speculative_solver_cooldown_s"] is not None:
                self._config["speculative_solver_cooldown_s"] = max(10.0, float(kwargs["speculative_solver_cooldown_s"]))
            if "proactive_interval_s" in kwargs and kwargs["proactive_interval_s"] is not None:
                self._config["proactive_interval_s"] = max(10.0, float(kwargs["proactive_interval_s"]))
            if "proactive_min_confidence" in kwargs and kwargs["proactive_min_confidence"] is not None:
                self._config["proactive_min_confidence"] = max(0.0, min(1.0, float(kwargs["proactive_min_confidence"])))
            if "visual_cooldown_s" in kwargs and kwargs["visual_cooldown_s"] is not None:
                self._config["visual_cooldown_s"] = max(30.0, float(kwargs["visual_cooldown_s"]))
            if "cadence_s" in kwargs and kwargs["cadence_s"] is not None:
                self._config["cadence_s"] = max(30.0, float(kwargs["cadence_s"]))
            if "max_rpm" in kwargs and kwargs["max_rpm"] is not None:
                self._config["max_rpm"] = max(1, int(kwargs["max_rpm"]))
            if "daily_call_cap" in kwargs and kwargs["daily_call_cap"] is not None:
                self._config["daily_call_cap"] = max(1, int(kwargs["daily_call_cap"]))
            if "dirty_checkpoint_idle_s" in kwargs and kwargs["dirty_checkpoint_idle_s"] is not None:
                self._config["dirty_checkpoint_idle_s"] = max(60.0, float(kwargs["dirty_checkpoint_idle_s"]))
            if "handover_min_idle_s" in kwargs and kwargs["handover_min_idle_s"] is not None:
                self._config["handover_min_idle_s"] = max(60.0, float(kwargs["handover_min_idle_s"]))
            if "stale_temp_age_hours" in kwargs and kwargs["stale_temp_age_hours"] is not None:
                self._config["stale_temp_age_hours"] = max(24.0, float(kwargs["stale_temp_age_hours"]))
        self._persist()
        self._wake_event.set()
        st = self.get_status()
        self._emit("steward.config.updated", {"config": st["config"]})
        return st

    def get_status(self) -> dict[str, Any]:
        now_m = self._clock()
        with self._lock:
            self._roll_daily_stats_locked()
            rpm_used = sum(1 for ts in self._rpm_window if (now_m - ts) < 60.0)
            pending = [dict(p) for p in reversed(self._proposals) if p.get("status") == "pending"]
            recent_ledger = [dict(a) for a in reversed(self._ledger[-25:])]
            all_ledger = [dict(a) for a in self._ledger]
            ho = dict(self._handover) if isinstance(self._handover, Mapping) else None
            proactive_status = {
                **self._proactive_monitor.get_status(),
                "enabled": bool(self._config.get("proactive_os_enabled", True)),
                "interval_s": float(self._config.get("proactive_interval_s", 300.0)),
                "min_confidence": float(self._config.get("proactive_min_confidence", 0.55)),
                "ticks_run": int(self._stats.get("proactive_ticks_run", 0)),
            }
            return {
                "enabled": bool(self._config.get("enabled", True)),
                "daemon_active": bool(self._task is not None and not self._task.done()),
                "running_sweep": self._running_sweep,
                "key_lane": "steward",
                "shade_persona": dict(RONOVA_SHADE_IDENTITY),
                "ronova_drama_level": str(self._config.get("ronova_drama_level", "auto")),
                "fast_model": STEWARD_LIGHTNING_MODEL,
                "deep_model": STEWARD_DEEP_MODEL,
                "current_regime": self._current_regime,
                "vagus_regime": self.current_vagus_regime(),
                "error_streak": self.recent_error_streak(),
                "rpm_used": rpm_used,
                "config": dict(self._config),
                "stats": dict(self._stats),
                "thresholds": dict(self._thresholds),
                "pending_proposals": pending,
                "recent_ledger": recent_ledger,
                "ledger": all_ledger,
                "proactive_os": proactive_status,
                "handover": ho,
                "skill_evolution": getattr(self, "_last_skill_migration", None),
            }


def register_steward_tools(registry: ToolRegistry, steward: StewardEngine) -> None:
    """Register Autonomous Steward inspection, sweep, and action tools."""

    async def _steward_status(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = steward.get_status()
        return ToolResult(ok=True, output=json.dumps({"ok": True, "status": st}, ensure_ascii=False, indent=2), summary="Steward status")

    async def _steward_run_sweep(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        kind = str(args.get("kind") or "all").strip().lower()
        force = bool(args.get("force", True))
        ws = str(args.get("workspace_path") or getattr(ctx, "active_workspace_path", "") or "").strip() or None
        err_txt = str(args.get("error_text") or "")
        res = await steward.run_sweep(kind=kind, workspace_path=ws, error_text=err_txt, force=force)
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"Steward sweep ({kind})",
        )

    def _run_skill_migration(*, dry_run: bool) -> dict[str, Any]:
        skills_mgr = steward._resolve(steward._skill_manager, "skill_manager")
        evo_reg = getattr(steward, "_skill_evolution", None)
        evo_state_path = steward._state_path.parent / "skill_evolution.json"
        migration_report = skill_evolution.migrate_callers(
            registry=registry,
            skill_manager=skills_mgr,
            evolution_registry=evo_reg,
            state_path=evo_state_path,
            dry_run=dry_run,
        )
        report_dict = migration_report.to_dict()
        setattr(steward, "_last_skill_migration", report_dict)
        if dry_run and migration_report.pending_migrations:
            pending_slugs = ", ".join(str(p.get("slug") or "") for p in migration_report.pending_migrations)
            logger.info(
                "Skill migration dry-run: %d pending across %d scanned skill(s) [%s]; run steward_act(action='migrate_skills') or set KIRI_AUTO_MIGRATE_SKILLS=1 to apply.",
                len(migration_report.pending_migrations),
                migration_report.scanned_skills,
                pending_slugs,
            )
        elif not dry_run and migration_report.migrated_skills:
            logger.info(
                "Skill migration applied: migrated %s (bumps=%s).",
                ", ".join(migration_report.migrated_skills),
                report_dict.get("version_bumps"),
            )
        else:
            logger.info(
                "Skill migration check (%s): scanned %d skill(s), 0 migrations needed.",
                "dry-run" if dry_run else "apply",
                migration_report.scanned_skills,
            )
        return report_dict

    async def _steward_act(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action == "approve":
            res = await steward.approve_proposal(str(args.get("id") or ""))
        elif action == "dismiss":
            res = steward.dismiss_proposal(str(args.get("id") or ""))
        elif action == "undo":
            res = await steward.undo_action(str(args.get("id") or ""))
        elif action == "ack_handover":
            res = steward.ack_handover()
        elif action == "configure":
            cfg_patch = args.get("config") if isinstance(args.get("config"), Mapping) else {}
            res = {"ok": True, "status": steward.configure(**dict(cfg_patch))}
        elif action == "migrate_skills":
            res = _run_skill_migration(dry_run=bool(args.get("dry_run", False)))
        elif action == "som_desktop_rescue":
            raw_hwnd = args.get("target_hwnd")
            res = await steward.propose_som_desktop_rescue(
                target_hwnd=int(raw_hwnd) if isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) else None,
                window_title=str(args.get("window_title") or ""), process_name=str(args.get("process_name") or ""),
                diagnosis=str(args.get("diagnosis") or ""), workspace_path=str(args.get("workspace_path") or "") or None,
            )
        else:
            res = {"ok": False, "error": f"Unknown steward action: {action}"}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"Steward action: {action}",
        )

    registry.register(
        ToolSpec(
            name="steward_status",
            description="Inspect Autonomous Steward status, Key-2 subconscious budget/RPM, pending Ring-1 proposals, handled-for-you undoable ledger, and Morning Handover brief.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            source="steward",
            handler=_steward_status,
        )
    )
    registry.register(
        ToolSpec(
            name="steward_run_sweep",
            description="Run an Autonomous Steward sweep (all, repo, downloads, system, ghost_shift, or speculative_solve) using the isolated Key-2 subconscious lane.",
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["all", "repo", "downloads", "system", "memory", "ghost_shift", "speculative_solve", "proactive"]},
                    "workspace_path": {"type": "string"},
                    "error_text": {"type": "string"},
                    "force": {"type": "boolean"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            source="steward",
            handler=_steward_run_sweep,
        )
    )
    registry.register(
        ToolSpec(
            name="steward_act",
            description="Approve or dismiss a Steward Ring-1 proposal, undo a reversible quarantine action, acknowledge the handover brief, or update Steward settings.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["approve", "dismiss", "undo", "ack_handover", "configure", "migrate_skills", "som_desktop_rescue"]},
                    "id": {"type": "string"},
                    "config": {"type": "object"},
                    "dry_run": {"type": "boolean"},
                    "target_hwnd": {"type": "integer"},
                    "diagnosis": {"type": "string"},
                    "window_title": {"type": "string"},
                    "process_name": {"type": "string"},
                    "workspace_path": {"type": "string"},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            source="steward",
            handler=_steward_act,
        )
    )
    auto_migrate = bool(steward._config.get("auto_migrate_skills", False)) or (
        os.environ.get("KIRI_AUTO_MIGRATE_SKILLS", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    try:
        _run_skill_migration(dry_run=not auto_migrate)
    except Exception:
        logger.debug("Skill caller migration skipped during tool load", exc_info=True)
