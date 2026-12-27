"""Win32 UIA semantic desktop sense with mandatory secret redaction and vision_som overlay."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

from core.security.arena_secret_redactor import (
    PLACEHOLDER_API_KEY,
    PLACEHOLDER_ENV,
    PLACEHOLDER_PASSWORD,
    PLACEHOLDER_SECRET,
    redact_text,
)
from core.vision_som import UIAElement, render_som_overlay, set_last_som_elements

_MODAL_CLASSES = (
    "#32770", "taskdialog", "nuidialog", "credential dialog", "operationstatuswindow", "toastwindow",
)
_TOAST_KW = ("toast", "notification")
_CRASH_KW = ("crash", "exception", "stopped working", "not responding", "fatal")
_PERM_KW = ("access denied", "permission", "credential", "uac", "elevat")
_ERR_KW = (
    "error", "failed", "warning", "alert", "connection lost", "retry", "unable to", "cannot",
)
_DESTRUCTIVE_TOKENS = (
    "format disk", "format drive", "factory reset", "reset pc", "delete all",
    "erase", "wipe", "uninstall", "shutdown", "restart now", "permanently delete",
)
_RESCUE_VERBS: tuple[tuple[str, float], ...] = (
    ("try again", 0.55), ("retry", 0.52), ("reconnect", 0.48), ("reload", 0.45),
    ("repair", 0.44), ("continue", 0.36), ("dismiss", 0.34), ("close", 0.32),
    ("ok", 0.30), ("allow", 0.28), ("cancel", 0.24), ("details", 0.20),
)
_CONTROL_WEIGHTS: dict[str, float] = {
    "Button": 0.35, "Hyperlink": 0.25, "MenuItem": 0.20,
    "TabItem": 0.12, "CheckBox": 0.10, "Edit": 0.06,
}

_PASSWORD_HINT_RE = re.compile(r"\b(?:password|passwd|pwd|passphrase|pin)\b", re.IGNORECASE)
_API_KEY_HINT_RE = re.compile(r"\b(?:api[\s_-]?key|apikey)\b", re.IGNORECASE)
_SECRET_HINT_RE = re.compile(r"\b(?:secret|token|credential|auth)\b", re.IGNORECASE)
_INLINE_ENV_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"([A-Z][A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_BENIGN_ENV_RE = re.compile(
    r"^(?:None|True|False|null|undefined|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class RedactedControlNode:
    """Single secret-redacted UIA semantic control node with SoM rescue metadata."""

    som_id: int; name: str; control_type: str; automation_id: str; value: str
    x: int; y: int; width: int; height: int; center_x: int; center_y: int
    hwnd: int; focused: bool; redacted_fields: tuple[str, ...]; rescue_score: float; is_destructive: bool

    def to_uia_element(self) -> UIAElement:
        return UIAElement(
            som_id=self.som_id, name=self.name, control_type=self.control_type,
            automation_id=self.automation_id, x=self.x, y=self.y,
            width=self.width, height=self.height, value=self.value,
            hwnd=self.hwnd, focused=self.focused,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "som_id": self.som_id, "name": self.name, "control_type": self.control_type,
            "automation_id": self.automation_id, "value": self.value,
            "rect": [self.x, self.y, self.width, self.height],
            "center": [self.center_x, self.center_y],
            "hwnd": self.hwnd, "focused": self.focused,
            "redacted_fields": list(self.redacted_fields),
            "rescue_score": round(self.rescue_score, 3), "is_destructive": self.is_destructive,
        }


@dataclass(frozen=True, slots=True)
class UIASemanticTree:
    """Secret-redacted semantic dialog/toast control tree fused with optional vision_som overlay."""

    hwnd: int; pid: int; process: str; title: str; class_name: str
    is_blocking_dialog: bool; dialog_kind: str; dialog_reasons: tuple[str, ...]
    is_fullscreen: bool; fullscreen_reason: str; redaction_count: int
    redaction_categories: dict[str, int]; nodes: tuple[RedactedControlNode, ...]
    primary_som_target: dict[str, Any] | None; som_overlay: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd, "pid": self.pid, "process": self.process,
            "title": self.title, "class_name": self.class_name,
            "is_blocking_dialog": self.is_blocking_dialog, "dialog_kind": self.dialog_kind,
            "dialog_reasons": list(self.dialog_reasons), "is_fullscreen": self.is_fullscreen,
            "fullscreen_reason": self.fullscreen_reason, "redaction_count": self.redaction_count,
            "redaction_categories": dict(self.redaction_categories),
            "nodes": [n.to_dict() for n in self.nodes],
            "primary_som_target": self.primary_som_target, "som_overlay": self.som_overlay,
        }


def _rect_area(rect: Any) -> int:
    if rect is None:
        return 0
    return max(0, int(rect.right) - int(rect.left)) * max(0, int(rect.bottom) - int(rect.top))


def _is_destructive(label: str) -> bool:
    low = str(label or "").strip().lower()
    return bool(low) and any(tok in low for tok in _DESTRUCTIVE_TOKENS)


def _score_node(el: UIAElement, name: str, auto_id: str, destructive: bool) -> float:
    if destructive:
        return -1.0
    score = _CONTROL_WEIGHTS.get(el.control_type, 0.04)
    low = f"{name} {auto_id}".lower()
    for verb, weight in _RESCUE_VERBS:
        if re.search(rf"\b{re.escape(verb)}\b", low):
            score += weight
            break
    if el.focused:
        score += 0.12
    return round(score, 3)


def redact_uia_text(text: str, *, stats: dict[str, int] | None = None) -> str:
    """Redact API keys, Bearer/JWT tokens, passwords, and inline .env assignments from UIA text."""
    if not text:
        return text
    cleaned = redact_text(text, stats=stats)

    def _sub_inline_env(match: re.Match[str]) -> str:
        prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        stripped = val.strip()
        if not stripped or _BENIGN_ENV_RE.match(stripped):
            return match.group(0)
        if stats is not None:
            stats["env_secret"] = stats.get("env_secret", 0) + 1
        if dq is not None:
            return f'{prefix}"{PLACEHOLDER_ENV}"'
        if sq is not None:
            return f"{prefix}'{PLACEHOLDER_ENV}'"
        return f"{prefix}{PLACEHOLDER_ENV}"

    return _INLINE_ENV_ASSIGN_RE.sub(_sub_inline_env, cleaned)


def classify_dialog_snapshot(
    snapshot: Any, *, decision: Any | None = None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Classify whether a window snapshot represents a blocking dialog, crash, permission, or error toast."""
    if decision is not None and bool(getattr(decision, "is_fullscreen", False)):
        return False, "fullscreen_suppressed", (str(getattr(decision, "reason", "fullscreen")),)

    hwnd = int(getattr(snapshot, "hwnd", 0) or 0)
    is_shell = bool(getattr(snapshot, "is_shell_or_desktop", False))
    pid = int(getattr(snapshot, "pid", 0) or 0)
    own_pid = int(getattr(snapshot, "own_pid", -1))
    if hwnd == 0 or is_shell or pid == own_pid:
        return False, "ignored_window", ("non_target",)

    cls_low = str(getattr(snapshot, "class_name", "") or "").strip().lower()
    title_low = str(getattr(snapshot, "title", "") or "").strip().lower()
    is_modal = any(tok in cls_low for tok in _MODAL_CLASSES)
    is_core = "windows.ui.core.corewindow" in cls_low
    has_toast = any(tok in title_low or tok in cls_low for tok in _TOAST_KW)
    has_crash = any(tok in title_low for tok in _CRASH_KW)
    has_perm = any(tok in title_low for tok in _PERM_KW)
    has_err = any(tok in title_low for tok in _ERR_KW)

    w_area = _rect_area(getattr(snapshot, "window_rect", None))
    m_area = _rect_area(getattr(snapshot, "monitor_rect", None))
    is_maximized = bool(getattr(snapshot, "is_maximized_with_chrome", False))
    is_compact = bool(not is_maximized and w_area > 0 and m_area > 0 and w_area < m_area * 0.45)

    reasons = [f"class:{cls_low}"] if is_modal else []
    for flag, label in (
        (has_toast, "keyword:toast"), (has_crash, "keyword:crash"),
        (has_perm, "keyword:permission"), (has_err, "keyword:error"),
        (is_compact, "compact_geometry"),
    ):
        if flag:
            reasons.append(label)

    if is_modal or (is_core and (has_toast or has_err or has_crash)) or (
        is_compact and (has_toast or has_err or has_crash or has_perm)
    ):
        kind = (
            "error_toast" if has_toast else
            "crash_dialog" if has_crash else
            "permission_dialog" if has_perm else
            "blocking_dialog"
        )
        return True, kind, tuple(reasons)
    return False, "normal", ()


def redact_uia_node(el: UIAElement) -> tuple[RedactedControlNode, dict[str, int]]:
    """Redact secrets from a UIAElement and compute its rescue score and destructive flag."""
    stats: dict[str, int] = {}
    raw_name, raw_aid, raw_val = str(el.name or ""), str(el.automation_id or ""), str(el.value or "")
    clean_name = redact_uia_text(raw_name, stats=stats)
    clean_aid = redact_uia_text(raw_aid, stats=stats)
    clean_val = redact_uia_text(raw_val, stats=stats)

    if el.control_type in ("Edit", "Document", "Text") and clean_val and not clean_val.startswith("[REDACTED:"):
        hint = f"{raw_name} {raw_aid}"
        if _PASSWORD_HINT_RE.search(hint):
            clean_val = PLACEHOLDER_PASSWORD
            stats["password"] = stats.get("password", 0) + 1
        elif _API_KEY_HINT_RE.search(hint):
            clean_val = PLACEHOLDER_API_KEY
            stats["api_key"] = stats.get("api_key", 0) + 1
        elif _SECRET_HINT_RE.search(hint):
            clean_val = PLACEHOLDER_SECRET
            stats["secret"] = stats.get("secret", 0) + 1

    redacted_fields = tuple(
        field_name
        for field_name, before, after in (
            ("name", raw_name, clean_name),
            ("automation_id", raw_aid, clean_aid),
            ("value", raw_val, clean_val),
        )
        if after != before
    )
    destructive = _is_destructive(clean_name) or _is_destructive(clean_aid)
    node = RedactedControlNode(
        som_id=int(el.som_id), name=clean_name[:120], control_type=str(el.control_type or ""),
        automation_id=clean_aid[:80], value=clean_val[:120],
        x=int(el.x), y=int(el.y), width=int(el.width), height=int(el.height),
        center_x=int(el.center_x), center_y=int(el.center_y),
        hwnd=int(el.hwnd or 0), focused=bool(el.focused),
        redacted_fields=redacted_fields,
        rescue_score=_score_node(el, clean_name, clean_aid, destructive),
        is_destructive=destructive,
    )
    return node, stats


def render_rescue_som_overlay(
    nodes: Sequence[RedactedControlNode],
    image_bytes: bytes | None,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    jpeg_quality: int = 85,
) -> dict[str, Any] | None:
    """Render a thin vision_som rescue overlay excluding destructive targets."""
    if not image_bytes:
        return None
    safe_elements = [
        n.to_uia_element() for n in nodes if not n.is_destructive and n.width > 0 and n.height > 0
    ]
    if not safe_elements:
        return None
    b64 = render_som_overlay(
        image_bytes, safe_elements,
        origin_x=origin_x, origin_y=origin_y,
        scale_x=scale_x, scale_y=scale_y, jpeg_quality=jpeg_quality,
    )
    return {
        "image_b64": b64,
        "element_count": len(safe_elements),
        "target_som_ids": [e.som_id for e in safe_elements],
    }


def collect_uia_semantic_tree(
    snapshot: Any,
    *,
    elements: Sequence[UIAElement] = (),
    decision: Any | None = None,
    image_bytes: bytes | None = None,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    max_nodes: int = 40,
    cache_som: bool = True,
) -> UIASemanticTree:
    """Build a secret-redacted UIA semantic control tree fused with an optional vision_som rescue overlay."""
    is_blocking, dialog_kind, dialog_reasons = classify_dialog_snapshot(snapshot, decision=decision)
    total_stats: dict[str, int] = {}
    clean_title = redact_uia_text(str(getattr(snapshot, "title", "") or ""), stats=total_stats)
    cap = max(1, min(100, int(max_nodes)))

    nodes: list[RedactedControlNode] = []
    cached_safe: list[UIAElement] = []
    for el in elements:
        if len(nodes) >= cap or el.width <= 0 or el.height <= 0:
            continue
        node, node_stats = redact_uia_node(el)
        for key, count in node_stats.items():
            total_stats[key] = total_stats.get(key, 0) + count
        nodes.append(node)
        cached_safe.append(node.to_uia_element())

    if cached_safe and cache_som:
        set_last_som_elements(cached_safe)

    safe_targets = sorted(
        (n for n in nodes if not n.is_destructive and n.rescue_score > 0.0),
        key=lambda n: (-n.rescue_score, n.som_id),
    )
    som_overlay = render_rescue_som_overlay(
        nodes, image_bytes,
        origin_x=origin_x, origin_y=origin_y, scale_x=scale_x, scale_y=scale_y,
    )
    return UIASemanticTree(
        hwnd=int(getattr(snapshot, "hwnd", 0) or 0),
        pid=int(getattr(snapshot, "pid", 0) or 0),
        process=str(getattr(snapshot, "process", "") or ""),
        title=clean_title[:180],
        class_name=str(getattr(snapshot, "class_name", "") or ""),
        is_blocking_dialog=is_blocking,
        dialog_kind=dialog_kind,
        dialog_reasons=dialog_reasons,
        is_fullscreen=bool(getattr(decision, "is_fullscreen", False)) if decision is not None else False,
        fullscreen_reason=str(getattr(decision, "reason", "")) if decision is not None else "",
        redaction_count=sum(total_stats.values()),
        redaction_categories=total_stats,
        nodes=tuple(nodes),
        primary_som_target=safe_targets[0].to_dict() if safe_targets else None,
        som_overlay=som_overlay,
    )
