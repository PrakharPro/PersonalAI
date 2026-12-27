from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from core import vision_som
from core.vision_som import UIAElement, enrich_som_anchors, enumerate_uia_elements, get_last_som_element
from plugins.senses.win32_uia_tree import (
    SemanticControl,
    is_password_or_credential_control,
    redact_semantic_text,
    snapshot_semantic_controls,
)


class _Rect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


@dataclass
class _DuckNode:
    Name: str
    ControlTypeName: str
    AutomationId: str
    BoundingRectangle: _Rect
    ClassName: str = ""
    Value: str = ""
    IsPassword: bool = False
    _children: list[_DuckNode] | None = None

    def GetChildren(self) -> list[_DuckNode]:
        return list(self._children or [])


def test_is_password_or_credential_control_flags_all_sensitive_variants() -> None:
    assert is_password_or_credential_control(is_password=True, control_type="Edit", name="Field") is True
    assert is_password_or_credential_control(control_type="PasswordBox", name="Login") is True
    assert is_password_or_credential_control(class_name="Edit", style=0x0020, name="Text") is True
    assert is_password_or_credential_control(control_type="Edit", name="Enter API Key") is True
    assert is_password_or_credential_control(control_type="Edit", automation_id="txt_passwd") is True
    assert is_password_or_credential_control(control_type="Button", name="Reset Password") is False
    assert is_password_or_credential_control(control_type="Edit", name="Search query") is False


def test_redact_semantic_text_scrubs_tokens_and_env_secrets() -> None:
    raw = (
        "Failed with sk-proj-1234567890abcdefghij "
        "Authorization: Bearer abcdef1234567890 "
        "OPENAI_API_KEY=sk-live-zzzzzzzzzzzzzzzz"
    )
    cleaned, changed = redact_semantic_text(raw)
    assert changed is True
    assert "sk-proj-1234567890abcdefghij" not in cleaned
    assert "abcdef1234567890" not in cleaned
    assert "sk-live-zzzzzzzzzzzzzzzz" not in cleaned
    assert "[REDACTED:" in cleaned

    plain, plain_changed = redact_semantic_text("Connection timed out. Retry?")
    assert plain == "Connection timed out. Retry?"
    assert plain_changed is False


def test_snapshot_dialog_tree_skips_passwords_and_redacts_messages() -> None:
    dialog_tree = {
        "name": "Connection Error",
        "class_name": "#32770",
        "control_type": "Window",
        "rect": [100, 100, 420, 260],
        "children": [
            {
                "name": "Auth failed using token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig1234567890",
                "control_type": "Text",
                "automation_id": "lblMsg",
                "rect": [120, 140, 380, 40],
            },
            {
                "name": "Password",
                "control_type": "Edit",
                "automation_id": "txtPwd",
                "is_password": True,
                "value": "hunter2!",
                "rect": [120, 190, 200, 24],
                "children": [
                    {"name": "ChildSecret", "control_type": "Text", "value": "should-skip", "rect": [120, 190, 10, 10]}
                ],
            },
            {
                "name": "LegacySecret",
                "class_name": "Edit",
                "control_type": "Edit",
                "style": 0x0020,
                "value": "topsecret",
                "rect": [120, 215, 200, 24],
            },
            {
                "name": "API Key",
                "control_type": "Edit",
                "value": "sk-proj-99999999999999999999",
                "rect": [120, 235, 200, 20],
            },
            {
                "name": "Retry",
                "control_type": "Button",
                "automation_id": "btnRetry",
                "rect": [280, 310, 90, 30],
            },
        ],
    }

    controls = snapshot_semantic_controls(hwnd=42, tree_provider=lambda _h: dialog_tree)
    names = [c.name for c in controls]
    assert "Password" not in names
    assert "ChildSecret" not in names
    assert "LegacySecret" not in names
    assert "API Key" not in names
    assert "Retry" in names

    retry = next(c for c in controls if c.automation_id == "btnRetry")
    assert retry.dialog_kind == "error_dialog"
    assert retry.dialog_title == "Connection Error"
    assert retry.role == "dialog_action"

    msg = next(c for c in controls if c.automation_id == "lblMsg")
    assert msg.role == "dialog_message"
    assert msg.redacted is True
    assert "eyJhbGciOiJIUzI1NiJ9" not in msg.name


def test_snapshot_error_toast_and_duck_typed_nodes() -> None:
    toast = _DuckNode(
        Name="Sync Notification",
        ControlTypeName="ControlType.Window",
        AutomationId="toastRoot",
        ClassName="ToastWindow",
        BoundingRectangle=_Rect(1000, 700, 1340, 820),
        _children=[
            _DuckNode(
                Name="Upload failed: permission denied",
                ControlTypeName="ControlType.Text",
                AutomationId="toastBody",
                BoundingRectangle=_Rect(1010, 730, 1320, 765),
            ),
            _DuckNode(
                Name="Dismiss",
                ControlTypeName="ControlType.Button",
                AutomationId="toastDismiss",
                BoundingRectangle=_Rect(1220, 775, 1310, 805),
            ),
        ],
    )
    controls = snapshot_semantic_controls(hwnd=99, tree_provider=lambda _h: toast)
    body = next(c for c in controls if c.automation_id == "toastBody")
    dismiss = next(c for c in controls if c.automation_id == "toastDismiss")
    assert body.dialog_kind == "error_toast"
    assert body.role == "error_toast"
    assert dismiss.role == "toast_action"
    assert dismiss.to_dict()["center"] == [1265, 790]


def test_snapshot_respects_depth_nodes_and_cycles() -> None:
    cyclic: dict[str, Any] = {"name": "Root", "control_type": "Window", "rect": [0, 0, 100, 100], "children": []}
    deep: dict[str, Any] = {"name": "L1", "control_type": "Pane", "rect": [0, 0, 50, 50], "children": []}
    deep["children"].append({"name": "L2", "control_type": "Button", "rect": [10, 10, 20, 20], "children": [cyclic]})
    cyclic["children"].append(deep)

    depth_limited = snapshot_semantic_controls(max_depth=1, max_nodes=10, tree_provider=lambda _h: cyclic)
    assert [c.name for c in depth_limited] == ["Root", "L1"]

    node_limited = snapshot_semantic_controls(max_depth=4, max_nodes=2, tree_provider=lambda _h: cyclic)
    assert len(node_limited) == 2


def test_snapshot_graceful_fallback_non_win32_and_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plugins.senses.win32_uia_tree.sys.platform", "linux")
    assert snapshot_semantic_controls(hwnd=1) == []

    def _boom(_h: int | None) -> Any:
        raise RuntimeError("UIA COM failure")

    assert snapshot_semantic_controls(hwnd=1, tree_provider=_boom) == []


def test_enrich_som_anchors_merges_semantics_drops_passwords_and_redacts() -> None:
    controls = [
        SemanticControl(
            name="Disk quota exceeded",
            control_type="Text",
            automation_id="lblErr",
            role="dialog_message",
            dialog_title="Save Failed",
            dialog_kind="error_dialog",
            x=20,
            y=40,
            width=200,
            height=30,
        ),
        SemanticControl(
            name="Retry",
            control_type="Button",
            automation_id="btnRetry",
            role="dialog_action",
            dialog_title="Save Failed",
            dialog_kind="error_dialog",
            x=100,
            y=100,
            width=80,
            height=28,
        ),
    ]
    elements = [
        UIAElement(som_id=1, name="Password", control_type="Edit", automation_id="txtPwd", x=10, y=10, width=100, height=20, value="secret123"),
        UIAElement(som_id=2, name="", control_type="Button", automation_id="btnRetry", x=100, y=100, width=80, height=28),
        UIAElement(som_id=3, name="Bearer abcdef1234567890", control_type="Text", automation_id="lblTok", x=20, y=200, width=150, height=20),
    ]

    enriched = enrich_som_anchors(elements, semantic_controls=controls)
    assert len(enriched) == 2
    assert enriched[0].som_id == 1
    assert enriched[0].name == "Retry"
    assert enriched[0].semantic_role == "dialog_action"
    assert enriched[0].dialog_context == "[error_dialog] Save Failed"
    assert enriched[0].semantic_text == "Disk quota exceeded"
    assert "abcdef1234567890" not in enriched[1].name
    assert "[REDACTED:" in enriched[1].name

    plain_dict = UIAElement(som_id=9, name="OK", control_type="Button", automation_id="ok", x=0, y=0, width=20, height=20).to_dict()
    assert "semantic_role" not in plain_dict
    assert "dialog_context" not in plain_dict
    assert "semantic_text" not in plain_dict


def test_enumerate_uia_elements_wires_snapshot_semantic_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision_som.sys, "platform", "win32")

    async def _fake_request(payload: dict[str, Any], *, timeout_s: float = 8.0) -> dict[str, Any]:
        return {
            "ok": True,
            "elements": [
                {"name": "Password", "control_type": "Edit", "automation_id": "pwd", "x": 10, "y": 10, "width": 120, "height": 24, "hwnd": 7},
                {"name": "Retry", "control_type": "Button", "automation_id": "btnRetry", "x": 100, "y": 100, "width": 80, "height": 28, "hwnd": 7},
            ],
        }

    def _fake_snapshot(*, hwnd: int | None = None, max_depth: int = 4, max_nodes: int = 48) -> list[SemanticControl]:
        assert hwnd == 7
        return [
            SemanticControl(
                name="Network dropped",
                control_type="Text",
                automation_id="msg",
                role="error_toast",
                dialog_title="Sync Toast",
                dialog_kind="error_toast",
                x=0,
                y=0,
                width=200,
                height=30,
                hwnd=7,
            ),
            SemanticControl(
                name="Retry",
                control_type="Button",
                automation_id="btnRetry",
                role="toast_action",
                dialog_title="Sync Toast",
                dialog_kind="error_toast",
                x=100,
                y=100,
                width=80,
                height=28,
                hwnd=7,
            ),
        ]

    monkeypatch.setattr(vision_som._DAEMON, "request", _fake_request)
    monkeypatch.setattr(vision_som, "snapshot_semantic_controls", _fake_snapshot)

    result = asyncio.run(enumerate_uia_elements(target_hwnd=7))
    assert len(result) == 1
    assert result[0].som_id == 1
    assert result[0].name == "Retry"
    assert result[0].semantic_role == "toast_action"
    assert result[0].dialog_context == "[error_toast] Sync Toast"
    assert get_last_som_element(1) == result[0]


def test_enrich_som_anchors_falls_back_when_snapshot_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(**_kwargs: Any) -> list[SemanticControl]:
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(vision_som, "snapshot_semantic_controls", _boom)
    els = [UIAElement(som_id=1, name="OK", control_type="Button", automation_id="btnOk", x=10, y=10, width=50, height=20)]
    out = enrich_som_anchors(els, target_hwnd=12)
    assert len(out) == 1
    assert out[0].name == "OK"
    assert out[0].semantic_role == ""
