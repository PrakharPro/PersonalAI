"""Focused unit tests for wiring redacted Win32 UIA trees into vision_som."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from core import vision_som
from core.vision_som import enumerate_uia_elements, get_last_som_element
from plugins.senses.win32_uia_tree import SemanticControl, uia_tree_to_som_redacted


def test_uia_tree_to_som_redacted_scrubs_secrets_and_drops_passwords() -> None:
    tree = {
        "name": "Auth Error OPENAI_API_KEY=sk-proj-1234567890abcdefghij",
        "class_name": "#32770",
        "control_type": "Window",
        "rect": [100, 100, 480, 300],
        "children": [
            {
                "name": "Key AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456",
                "control_type": "Text",
                "automation_id": "lblGcp",
                "rect": [120, 130, 360, 24],
            },
            {
                "name": "AWS AKIAIOSFODNN7EXAMPLE gh ghp_1234567890abcdefghij123456",
                "control_type": "Text",
                "automation_id": "lblAws",
                "rect": [120, 160, 360, 24],
            },
            {
                "name": "Authorization: Bearer super_secret_bearer_token_987",
                "control_type": "Text",
                "automation_id": "lblBearer",
                "rect": [120, 190, 360, 24],
            },
            {
                "name": "JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456",
                "control_type": "Text",
                "automation_id": "lblJwt",
                "rect": [120, 220, 360, 24],
            },
            {
                "name": "DATABASE_URL=postgres://admin:dbpass99@localhost/prod password=Hunter2Secret!",
                "control_type": "Text",
                "automation_id": "lblEnv",
                "rect": [120, 250, 360, 24],
            },
            {
                "name": "Password",
                "control_type": "Edit",
                "automation_id": "txtPwd",
                "is_password": True,
                "value": "MyPlainPass!99",
                "rect": [120, 280, 200, 24],
            },
            {
                "name": "Retry",
                "control_type": "Button",
                "automation_id": "btnRetry",
                "rect": [340, 330, 90, 30],
            },
        ],
    }

    rows = uia_tree_to_som_redacted(hwnd=55, tree_provider=lambda _h: tree)
    serialized = str(rows)
    for secret in (
        "sk-proj-1234567890abcdefghij",
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_1234567890abcdefghij123456",
        "super_secret_bearer_token_987",
        "eyJhbGciOiJIUzI1NiJ9",
        "dbpass99",
        "Hunter2Secret!",
        "MyPlainPass!99",
    ):
        assert secret not in serialized

    assert all(r["automation_id"] != "txtPwd" for r in rows)
    assert [r["som_id"] for r in rows] == list(range(1, len(rows) + 1))

    retry = next(r for r in rows if r["automation_id"] == "btnRetry")
    assert retry["semantic_role"] == "dialog_action"
    assert retry["dialog_context"].startswith("[error_dialog]")
    assert "[REDACTED:" in retry["dialog_context"]
    assert retry["hwnd"] == 55
    assert retry["focused"] is False


def test_uia_tree_to_som_redacted_defense_in_depth_for_supplied_controls() -> None:
    controls = [
        SemanticControl(
            name="Password",
            control_type="Edit",
            automation_id="txt_pw",
            role="control",
            dialog_title="Login Error",
            dialog_kind="error_dialog",
            x=10,
            y=10,
            width=120,
            height=24,
            value="TopSecret123",
        ),
        SemanticControl(
            name="Token Bearer secret_tok_987654321",
            control_type="Text",
            automation_id="lbl_tok",
            role="dialog_message",
            dialog_title="Login Error",
            dialog_kind="error_dialog",
            x=10,
            y=40,
            width=220,
            height=24,
        ),
        SemanticControl(
            name="ZeroArea",
            control_type="Button",
            automation_id="btn_zero",
            role="dialog_action",
            dialog_title="Login Error",
            dialog_kind="error_dialog",
            x=10,
            y=80,
            width=0,
            height=24,
        ),
    ]

    rows = uia_tree_to_som_redacted(controls=controls)
    assert len(rows) == 1
    assert rows[0]["automation_id"] == "lbl_tok"
    assert rows[0]["redacted"] is True
    assert "secret_tok_987654321" not in rows[0]["name"]
    assert "TopSecret123" not in str(rows)


def test_uia_tree_to_som_redacted_filters_and_deduplicates() -> None:
    controls = [
        SemanticControl(
            name="Normal Label",
            control_type="Text",
            automation_id="lbl_norm",
            role="control",
            dialog_title="Main",
            dialog_kind="",
            x=10,
            y=10,
            width=100,
            height=20,
        ),
        SemanticControl(
            name="Retry",
            control_type="Button",
            automation_id="btn_dup_aid",
            role="dialog_action",
            dialog_title="Oops",
            dialog_kind="error_dialog",
            x=50,
            y=50,
            width=80,
            height=28,
        ),
        SemanticControl(
            name="Cancel",
            control_type="Button",
            automation_id="btn_dup_rect",
            role="dialog_action",
            dialog_title="Oops",
            dialog_kind="error_dialog",
            x=200,
            y=200,
            width=80,
            height=28,
        ),
        SemanticControl(
            name="Dismiss Toast",
            control_type="Button",
            automation_id="btn_dismiss",
            role="toast_action",
            dialog_title="Alert",
            dialog_kind="error_toast",
            x=400,
            y=300,
            width=100,
            height=30,
        ),
    ]

    rows = uia_tree_to_som_redacted(
        controls=controls,
        dialog_only=True,
        existing_automation_ids=["btn_dup_aid"],
        existing_rects=[(201, 200, 81, 28, "Cancel")],
    )
    assert [r["automation_id"] for r in rows] == ["btn_dismiss"]

    queried = uia_tree_to_som_redacted(controls=controls, query="dismiss", max_elements=1)
    assert [r["automation_id"] for r in queried] == ["btn_dismiss"]


def test_enumerate_uia_elements_fallback_when_daemon_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision_som.sys, "platform", "win32")

    async def _empty_request(payload: dict[str, Any], *, timeout_s: float = 8.0) -> dict[str, Any] | None:
        return {"ok": True, "elements": []}

    def _fake_snapshot(*, hwnd: int | None = None, max_depth: int = 4, max_nodes: int = 48) -> list[SemanticControl]:
        assert hwnd == 21
        return [
            SemanticControl(
                name="API failed with sk-proj-99998888777766665555",
                control_type="Text",
                automation_id="lbl_err",
                role="dialog_message",
                dialog_title="Error",
                dialog_kind="error_dialog",
                x=20,
                y=40,
                width=260,
                height=24,
                hwnd=21,
            ),
            SemanticControl(
                name="Password",
                control_type="Edit",
                automation_id="txt_pw",
                role="control",
                dialog_title="Error",
                dialog_kind="error_dialog",
                x=20,
                y=70,
                width=180,
                height=24,
                value="SecretPw!",
                hwnd=21,
            ),
            SemanticControl(
                name="Close",
                control_type="Button",
                automation_id="btn_close",
                role="dialog_action",
                dialog_title="Error",
                dialog_kind="error_dialog",
                x=200,
                y=120,
                width=80,
                height=28,
                hwnd=21,
            ),
        ]

    monkeypatch.setattr(vision_som._DAEMON, "request", _empty_request)
    monkeypatch.setattr(vision_som, "snapshot_semantic_controls", _fake_snapshot)

    result = asyncio.run(enumerate_uia_elements(target_hwnd=21))
    assert [e.automation_id for e in result] == ["lbl_err", "btn_close"]
    assert "sk-proj-99998888777766665555" not in result[0].name
    assert "[REDACTED:" in result[0].name
    assert "SecretPw!" not in str([e.to_dict() for e in result])
    assert get_last_som_element(1) == result[0]
    assert get_last_som_element(2) == result[1]


def test_enumerate_uia_elements_merges_missing_dialog_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision_som.sys, "platform", "win32")

    async def _partial_request(payload: dict[str, Any], *, timeout_s: float = 8.0) -> dict[str, Any] | None:
        return {
            "ok": True,
            "elements": [
                {
                    "name": "OK",
                    "control_type": "Button",
                    "automation_id": "btn_ok",
                    "x": 100,
                    "y": 200,
                    "width": 80,
                    "height": 28,
                    "hwnd": 33,
                }
            ],
        }

    def _fake_snapshot(*, hwnd: int | None = None, max_depth: int = 4, max_nodes: int = 48) -> list[SemanticControl]:
        return [
            SemanticControl(
                name="Token Bearer leaked_token_abc123456",
                control_type="Text",
                automation_id="lbl_msg",
                role="dialog_message",
                dialog_title="Sync Error",
                dialog_kind="error_dialog",
                x=20,
                y=40,
                width=240,
                height=24,
                hwnd=33,
            ),
            SemanticControl(
                name="OK",
                control_type="Button",
                automation_id="btn_ok",
                role="dialog_action",
                dialog_title="Sync Error",
                dialog_kind="error_dialog",
                x=100,
                y=200,
                width=80,
                height=28,
                hwnd=33,
            ),
            SemanticControl(
                name="Retry",
                control_type="Button",
                automation_id="btn_retry",
                role="dialog_action",
                dialog_title="Sync Error",
                dialog_kind="error_dialog",
                x=200,
                y=200,
                width=80,
                height=28,
                hwnd=33,
            ),
            SemanticControl(
                name="Password",
                control_type="Edit",
                automation_id="txt_pwd",
                role="control",
                dialog_title="Sync Error",
                dialog_kind="error_dialog",
                x=20,
                y=100,
                width=160,
                height=24,
                value="HiddenPass!",
                hwnd=33,
            ),
        ]

    monkeypatch.setattr(vision_som._DAEMON, "request", _partial_request)
    monkeypatch.setattr(vision_som, "snapshot_semantic_controls", _fake_snapshot)

    result = asyncio.run(enumerate_uia_elements(target_hwnd=33))
    assert [e.automation_id for e in result] == ["btn_ok", "btn_retry"]
    assert [e.som_id for e in result] == [1, 2]
    assert "leaked_token_abc123456" not in str([e.to_dict() for e in result])
    assert "HiddenPass!" not in str([e.to_dict() for e in result])
    assert get_last_som_element(2) == result[1]
