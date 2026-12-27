"""Lightweight Windows UIA/Win32 semantic dialog and error-toast sense."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import re
import sys
from typing import Any

from core.security.arena_secret_redactor import PLACEHOLDER_ENV, redact_text

_ES_PASSWORD = 0x0020
_GWL_STYLE = -16
_MODAL_CLASSES = ("#32770", "taskdialog", "nuidialog", "credential dialog", "operationstatuswindow", "dialog")
_TOAST_CLASSES = ("toastwindow", "windows.ui.notifications", "notificationcenter")
_TOAST_KW = ("toast", "notification", "snackbar", "banner")
_ERROR_KW = (
    "error", "failed", "warning", "alert", "exception", "crash", "stopped working",
    "not responding", "fatal", "denied", "permission", "unable to", "cannot", "timeout", "connection lost",
)
_INPUT_TYPES = frozenset({"", "edit", "document", "combobox", "custom", "textbox"})
_ACTION_TYPES = frozenset({"button", "hyperlink", "menuitem", "splitbutton"})
_TEXT_TYPES = frozenset({"text", "static", "statictext", "label", "status"})
_CREDENTIAL_HINT_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:password|passwd|pwd|passphrase|pin|api[\s_-]?key|apikey|"
    r"secret|token|credential|otp|cvv|private[\s_-]?key|auth[\s_-]?code)(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)
_INLINE_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"([A-Z][A-Z0-9_]*(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL)[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_BENIGN_VAL_RE = re.compile(
    r"^(?:none|true|false|null|undefined|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SemanticControl:
    """Redacted semantic dialog/toast control node extracted from UIA or Win32."""

    name: str
    control_type: str
    automation_id: str
    role: str
    dialog_title: str
    dialog_kind: str
    x: int
    y: int
    width: int
    height: int
    value: str = ""
    hwnd: int = 0
    depth: int = 0
    redacted: bool = False

    @property
    def center_x(self) -> int:
        return self.x + self.width // 2

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name, "control_type": self.control_type, "automation_id": self.automation_id,
            "role": self.role, "dialog_title": self.dialog_title, "dialog_kind": self.dialog_kind,
            "rect": [self.x, self.y, self.width, self.height], "center": [self.center_x, self.center_y],
            "depth": self.depth,
        }
        if self.value:
            out["value"] = self.value
        if self.hwnd:
            out["hwnd"] = self.hwnd
        if self.redacted:
            out["redacted"] = True
        return out


def is_password_or_credential_control(
    *, name: str = "", control_type: str = "", automation_id: str = "",
    class_name: str = "", is_password: bool = False, style: int = 0,
) -> bool:
    """Return True if a control represents a password or sensitive credential input."""
    if is_password:
        return True
    ctype_low, cls_low = str(control_type or "").strip().lower(), str(class_name or "").strip().lower()
    if "password" in ctype_low or "password" in cls_low:
        return True
    if (int(style or 0) & _ES_PASSWORD) and (ctype_low in _INPUT_TYPES or "edit" in cls_low):
        return True
    if ctype_low in _INPUT_TYPES or "edit" in cls_low:
        hint = f"{name} {automation_id}".strip()
        if hint and _CREDENTIAL_HINT_RE.search(hint):
            return True
    return False


def redact_semantic_text(text: str) -> tuple[str, bool]:
    """Redact API keys, tokens, passwords, and inline env secrets from UIA text."""
    raw = str(text or "")
    if not raw:
        return "", False
    cleaned = redact_text(raw, stats={})

    def _sub_env(match: re.Match[str]) -> str:
        prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if not val.strip() or _BENIGN_VAL_RE.match(val.strip()):
            return match.group(0)
        return f'{prefix}"{PLACEHOLDER_ENV}"' if dq is not None else (
            f"{prefix}'{PLACEHOLDER_ENV}'" if sq is not None else f"{prefix}{PLACEHOLDER_ENV}"
        )

    cleaned = _INLINE_ENV_RE.sub(_sub_env, cleaned)
    return cleaned, cleaned != raw


def _read_attr(node: Any, *names: str, default: Any = "") -> Any:
    if isinstance(node, Mapping):
        for key in names:
            if key in node and node[key] is not None:
                return node[key]
        return default
    for attr in names:
        val = getattr(node, attr, None)
        if val is not None:
            return val
    return default


def _extract_rect(node: Any) -> tuple[int, int, int, int]:
    raw_rect = _read_attr(node, "rect", "bounding_rectangle", "BoundingRectangle", default=None)
    if isinstance(raw_rect, Mapping):
        x, y = int(raw_rect.get("x", raw_rect.get("left", 0)) or 0), int(raw_rect.get("y", raw_rect.get("top", 0)) or 0)
        w = int(raw_rect.get("width", raw_rect.get("w", 0)) or 0) or max(0, int(raw_rect.get("right", x)) - x)
        h = int(raw_rect.get("height", raw_rect.get("h", 0)) or 0) or max(0, int(raw_rect.get("bottom", y)) - y)
        return x, y, max(0, w), max(0, h)
    if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
        return int(raw_rect[0]), int(raw_rect[1]), max(0, int(raw_rect[2])), max(0, int(raw_rect[3]))
    if raw_rect is not None and all(hasattr(raw_rect, k) for k in ("left", "top", "right", "bottom")):
        x, y = int(raw_rect.left), int(raw_rect.top)
        return x, y, max(0, int(raw_rect.right) - x), max(0, int(raw_rect.bottom) - y)
    return (
        int(_read_attr(node, "x", default=0) or 0), int(_read_attr(node, "y", default=0) or 0),
        max(0, int(_read_attr(node, "width", default=0) or 0)), max(0, int(_read_attr(node, "height", default=0) or 0)),
    )


def _extract_children(node: Any) -> list[Any]:
    if isinstance(node, Mapping):
        kids = node.get("children")
        return list(kids) if isinstance(kids, Iterable) and not isinstance(kids, (str, bytes, Mapping)) else []
    getter = getattr(node, "GetChildren", None)
    if callable(getter):
        kids = getter()
        return list(kids) if kids is not None else []
    kids = getattr(node, "children", None)
    return list(kids) if isinstance(kids, Iterable) and not isinstance(kids, (str, bytes, Mapping)) else []


def _classify_container(class_name: str, control_type: str, title: str) -> str:
    cls_low, ctype_low, title_low = class_name.strip().lower(), control_type.strip().lower(), title.strip().lower()
    if any(t in cls_low for t in _TOAST_CLASSES) or any(k in title_low for k in _TOAST_KW):
        return "error_toast"
    if "windows.ui.core.corewindow" in cls_low and any(k in title_low for k in _ERROR_KW):
        return "error_toast"
    if any(m in cls_low for m in _MODAL_CLASSES) or ctype_low in ("window", "dialog", "pane"):
        if any(k in title_low for k in _ERROR_KW):
            return "error_dialog"
        if any(m in cls_low for m in _MODAL_CLASSES) or ctype_low == "dialog":
            return "dialog"
    return ""


def _infer_role(control_type: str, dialog_kind: str, text: str) -> str:
    ctype_low = control_type.strip().lower()
    if dialog_kind == "error_toast":
        return "toast_action" if ctype_low in _ACTION_TYPES else "error_toast"
    if dialog_kind in ("dialog", "error_dialog"):
        if ctype_low in _ACTION_TYPES:
            return "dialog_action"
        if ctype_low in _TEXT_TYPES or any(k in text.lower() for k in _ERROR_KW):
            return "dialog_message"
    return "control"


def _capture_win32_tree(hwnd: int | None, *, max_depth: int, max_nodes: int) -> dict[str, Any] | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    target = int(hwnd or 0) or int(user32.GetForegroundWindow() or 0)
    if not target or not user32.IsWindow(target):
        return None

    def _read_hwnd(h: int) -> dict[str, Any]:
        buf_t, buf_c, rect = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(128), wintypes.RECT()
        user32.GetWindowTextW(h, buf_t, 256)
        user32.GetClassNameW(h, buf_c, 128)
        user32.GetWindowRect(h, ctypes.byref(rect))
        cls_name = buf_c.value
        ctype = {"button": "Button", "edit": "Edit", "static": "Text"}.get(cls_name.lower(), "Window")
        return {
            "hwnd": int(h), "name": buf_t.value, "class_name": cls_name, "control_type": ctype,
            "style": int(user32.GetWindowLongW(h, _GWL_STYLE) or 0),
            "rect": [int(rect.left), int(rect.top), max(0, int(rect.right - rect.left)), max(0, int(rect.bottom - rect.top))],
            "children": [],
        }

    root = _read_hwnd(target)
    if max_depth <= 1:
        return root
    collected: list[dict[str, Any]] = []
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _enum_cb(child_h: int, _lparam: int) -> bool:
        if len(collected) >= max_nodes:
            return False
        if user32.IsWindowVisible(child_h):
            collected.append(_read_hwnd(int(child_h)))
        return True

    user32.EnumChildWindows(target, cb_type(_enum_cb), 0)
    root["children"] = collected
    return root


def snapshot_semantic_controls(
    *, hwnd: int | None = None, max_depth: int = 4, max_nodes: int = 48,
    tree_provider: Callable[[int | None], Any] | None = None,
) -> list[SemanticControl]:
    """Capture a bounded, password-safe, secret-redacted list of semantic UIA/Win32 controls."""
    depth_cap, node_cap = max(1, min(8, int(max_depth))), max(1, min(128, int(max_nodes)))
    try:
        if tree_provider is not None:
            raw_root = tree_provider(hwnd)
        elif sys.platform != "win32":
            return []
        else:
            raw_root = _capture_win32_tree(hwnd, max_depth=depth_cap, max_nodes=node_cap)
    except Exception:
        return []
    if raw_root is None:
        return []

    roots = list(raw_root) if isinstance(raw_root, (list, tuple)) else [raw_root]
    queue: deque[tuple[Any, int, str, str]] = deque((r, 0, "", "") for r in roots if r is not None)
    seen_ids: set[int] = set()
    results: list[SemanticControl] = []

    while queue and len(results) < node_cap:
        node, depth, ctx_title, ctx_kind = queue.popleft()
        obj_id = id(node)
        if obj_id in seen_ids or depth > depth_cap:
            continue
        seen_ids.add(obj_id)

        raw_name = str(_read_attr(node, "name", "Name", default="") or "").strip()
        raw_ctype = str(_read_attr(node, "control_type", "ControlTypeName", "controlType", default="") or "").strip()
        if raw_ctype.startswith("ControlType."):
            raw_ctype = raw_ctype.split(".", 1)[1]
        raw_aid = str(_read_attr(node, "automation_id", "AutomationId", default="") or "").strip()
        raw_cls = str(_read_attr(node, "class_name", "ClassName", default="") or "").strip()
        raw_val = str(_read_attr(node, "value", "Value", default="") or "").strip()
        if is_password_or_credential_control(
            name=raw_name, control_type=raw_ctype, automation_id=raw_aid, class_name=raw_cls,
            is_password=bool(_read_attr(node, "is_password", "IsPassword", default=False)),
            style=int(_read_attr(node, "style", default=0) or 0),
        ):
            continue

        clean_name, r_name = redact_semantic_text(raw_name)
        clean_aid, r_aid = redact_semantic_text(raw_aid)
        clean_val, r_val = redact_semantic_text(raw_val)
        detected_kind = _classify_container(raw_cls, raw_ctype, clean_name)
        eff_kind = detected_kind or ctx_kind
        eff_title = clean_name[:120] if detected_kind and clean_name else ctx_title
        clean_title, r_title = redact_semantic_text(eff_title) if eff_title else ("", False)
        x, y, w, h = _extract_rect(node)
        if clean_name or clean_val or clean_aid:
            results.append(SemanticControl(
                name=clean_name[:120], control_type=raw_ctype[:48], automation_id=clean_aid[:80],
                role=_infer_role(raw_ctype, eff_kind, f"{clean_name} {clean_val}"),
                dialog_title=clean_title[:120], dialog_kind=eff_kind,
                x=x, y=y, width=w, height=h, value=clean_val[:120],
                hwnd=int(_read_attr(node, "hwnd", default=hwnd or 0) or 0),
                depth=depth, redacted=(r_name or r_aid or r_val or r_title),
            ))
        if depth < depth_cap:
            for child in _extract_children(node):
                if child is not None and id(child) not in seen_ids:
                    queue.append((child, depth + 1, clean_title, eff_kind))
    return results


def uia_tree_to_som_redacted(
    *,
    hwnd: int | None = None,
    controls: Sequence[SemanticControl] | None = None,
    tree_provider: Callable[[int | None], Any] | None = None,
    max_depth: int = 4,
    max_nodes: int = 48,
    max_elements: int = 48,
    query: str = "",
    dialog_only: bool = False,
    existing_rects: Sequence[tuple[int, int, int, int, str]] | None = None,
    existing_automation_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Convert a Win32/UIA semantic tree into deduplicated, secret-redacted SoM element dicts."""
    elem_cap = max(1, min(128, int(max_elements)))
    clean_q = str(query or "").strip().lower()
    if controls is not None:
        source_controls = list(controls)
    else:
        source_controls = snapshot_semantic_controls(
            hwnd=hwnd,
            max_depth=max_depth,
            max_nodes=max_nodes,
            tree_provider=tree_provider,
        )

    default_ctx = ""
    msg_parts: list[str] = []
    for ctrl in source_controls:
        if is_password_or_credential_control(
            name=ctrl.name,
            control_type=ctrl.control_type,
            automation_id=ctrl.automation_id,
        ):
            continue
        clean_title, _ = redact_semantic_text(ctrl.dialog_title)
        if not default_ctx and ctrl.dialog_kind:
            default_ctx = f"[{ctrl.dialog_kind}] {clean_title}".strip()
        if ctrl.role in ("error_toast", "dialog_message"):
            raw_msg = ctrl.value or ctrl.name
            clean_msg, _ = redact_semantic_text(raw_msg)
            if clean_msg and clean_msg not in msg_parts and len(msg_parts) < 3:
                msg_parts.append(clean_msg)
    default_msg = " | ".join(msg_parts)[:180]

    seen_rects = list(existing_rects or ())
    seen_aids = {str(a).strip() for a in (existing_automation_ids or ()) if str(a).strip()}
    som_rows: list[dict[str, Any]] = []

    for ctrl in source_controls:
        if is_password_or_credential_control(
            name=ctrl.name,
            control_type=ctrl.control_type,
            automation_id=ctrl.automation_id,
        ):
            continue
        if ctrl.width <= 0 or ctrl.height <= 0:
            continue
        if dialog_only and (
            ctrl.dialog_kind not in ("dialog", "error_dialog", "error_toast")
            and ctrl.role not in ("dialog_action", "dialog_message", "error_toast", "toast_action")
        ):
            continue

        clean_name, r_name = redact_semantic_text(ctrl.name)
        clean_aid, r_aid = redact_semantic_text(ctrl.automation_id)
        clean_val, r_val = redact_semantic_text(ctrl.value)
        clean_title, r_title = redact_semantic_text(ctrl.dialog_title)
        was_redacted = bool(ctrl.redacted or r_name or r_aid or r_val or r_title)

        if clean_q:
            haystack = " ".join((clean_name, clean_aid, ctrl.control_type, clean_title, clean_val)).lower()
            if clean_q not in haystack:
                continue

        if clean_aid and clean_aid in seen_aids:
            continue
        dup = False
        name_low = clean_name.lower()
        for sx, sy, sw, sh, sname in seen_rects:
            if (
                abs(ctrl.x - sx) <= 3
                and abs(ctrl.y - sy) <= 3
                and abs(ctrl.width - sw) <= 4
                and abs(ctrl.height - sh) <= 4
            ):
                if not name_low or name_low == str(sname or "").lower():
                    dup = True
                    break
        if dup:
            continue

        seen_rects.append((ctrl.x, ctrl.y, ctrl.width, ctrl.height, clean_name))
        if clean_aid:
            seen_aids.add(clean_aid)

        dlg_ctx = f"[{ctrl.dialog_kind}] {clean_title}".strip() if ctrl.dialog_kind else default_ctx
        sem_txt = (clean_val or clean_name) if ctrl.role in ("error_toast", "dialog_message") else default_msg
        som_rows.append(
            {
                "som_id": len(som_rows) + 1,
                "name": clean_name[:120],
                "control_type": str(ctrl.control_type or "")[:48],
                "automation_id": clean_aid[:80],
                "x": int(ctrl.x),
                "y": int(ctrl.y),
                "width": int(ctrl.width),
                "height": int(ctrl.height),
                "value": clean_val[:120],
                "hwnd": int(ctrl.hwnd or hwnd or 0),
                "focused": False,
                "semantic_role": ctrl.role,
                "dialog_context": dlg_ctx[:160],
                "semantic_text": sem_txt[:180],
                "redacted": was_redacted,
            }
        )
        if len(som_rows) >= elem_cap:
            break
    return som_rows


def summarize_semantic_controls(controls: Sequence[SemanticControl]) -> dict[str, Any]:
    """Summarize safe, secret-redacted UIA semantic controls into dialog metadata."""
    dialog_kind = ""
    dialog_title = ""
    control_count = 0
    action_count = 0
    message_count = 0
    redacted_count = 0
    messages: list[str] = []

    for ctrl in controls:
        if is_password_or_credential_control(
            name=ctrl.name,
            control_type=ctrl.control_type,
            automation_id=ctrl.automation_id,
        ):
            continue
        clean_name, r_name = redact_semantic_text(ctrl.name)
        clean_val, r_val = redact_semantic_text(ctrl.value)
        clean_title, r_title = redact_semantic_text(ctrl.dialog_title)
        control_count += 1
        if ctrl.redacted or r_name or r_val or r_title:
            redacted_count += 1
        if not dialog_kind and ctrl.dialog_kind:
            dialog_kind = str(ctrl.dialog_kind)
        if not dialog_title:
            dialog_title = clean_title or clean_name
        if ctrl.role in ("dialog_action", "toast_action") or ctrl.control_type.strip().lower() in _ACTION_TYPES:
            action_count += 1
        if ctrl.role in ("dialog_message", "error_toast"):
            message_count += 1
            msg = (clean_val or clean_name).strip()
            if msg and msg not in messages and len(messages) < 5:
                messages.append(msg[:180])

    return {
        "dialog_kind": dialog_kind or "window",
        "dialog_title": (dialog_title or "")[:120],
        "control_count": control_count,
        "action_count": action_count,
        "message_count": message_count,
        "redacted_count": redacted_count,
        "messages": messages,
    }
