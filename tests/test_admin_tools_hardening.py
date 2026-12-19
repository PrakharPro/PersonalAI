from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from core.tools import admin_tools
from core.tools.registry import ToolContext, ToolRegistry


class _FakeProc:
    def __init__(
        self,
        *,
        communicate_exc: BaseException | None = None,
        communicate_result: tuple[bytes, bytes] = (b"ok", b""),
        returncode: int | None = 0,
        kill_exc: BaseException | None = None,
        wait_exc: BaseException | None = None,
        wait_delay_s: float = 0.0,
    ) -> None:
        self._communicate_exc = communicate_exc
        self._communicate_result = communicate_result
        self.returncode = returncode
        self._kill_exc = kill_exc
        self._wait_exc = wait_exc
        self._wait_delay_s = wait_delay_s
        self.kill_calls = 0
        self.wait_calls = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._communicate_exc is not None:
            raise self._communicate_exc
        return self._communicate_result

    def kill(self) -> None:
        self.kill_calls += 1
        if self._kill_exc is not None:
            raise self._kill_exc

    async def wait(self) -> int:
        self.wait_calls += 1
        if self._wait_delay_s:
            await asyncio.sleep(self._wait_delay_s)
        if self._wait_exc is not None:
            raise self._wait_exc
        self.returncode = -9
        return self.returncode


@pytest.mark.asyncio
async def test_run_argv_timeout_kills_and_reaps_process(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(communicate_exc=TimeoutError(), returncode=None)

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(admin_tools.asyncio, "create_subprocess_exec", _fake_exec)

    rc, out, err = await admin_tools._run_argv(["dummy"], timeout_s=0.1)
    assert rc == -1
    assert out == ""
    assert err == "Command timed out after 0.1s"
    assert proc.kill_calls == 1
    assert proc.wait_calls == 1


@pytest.mark.asyncio
async def test_run_argv_timeout_handles_process_lookup_error_on_kill_and_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(
        communicate_exc=TimeoutError(),
        returncode=None,
        kill_exc=ProcessLookupError(),
        wait_exc=ProcessLookupError(),
    )

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(admin_tools.asyncio, "create_subprocess_exec", _fake_exec)

    rc, out, err = await admin_tools._run_argv(["dummy"], timeout_s=0.25)
    assert (rc, out, err) == (-1, "", "Command timed out after 0.25s")
    assert proc.kill_calls == 1
    assert proc.wait_calls == 1


@pytest.mark.asyncio
async def test_run_argv_timeout_handles_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(communicate_exc=TimeoutError(), returncode=None, wait_exc=TimeoutError())

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(admin_tools.asyncio, "create_subprocess_exec", _fake_exec)

    rc, out, err = await admin_tools._run_argv(["dummy"], timeout_s=0.5)
    assert (rc, out, err) == (-1, "", "Command timed out after 0.5s")
    assert proc.kill_calls == 1
    assert proc.wait_calls == 1


@pytest.mark.asyncio
async def test_run_argv_success_does_not_kill_or_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(communicate_result=(b"hello", b"warn"), returncode=0)

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(admin_tools.asyncio, "create_subprocess_exec", _fake_exec)

    rc, out, err = await admin_tools._run_argv(["dummy"], timeout_s=1.0)
    assert (rc, out, err) == (0, "hello", "warn")
    assert proc.kill_calls == 0
    assert proc.wait_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_port", [True, False, "8080", 80.5, 0, -1, 65536, 99999])
async def test_port_process_doctor_list_ports_rejects_invalid_port(
    monkeypatch: pytest.MonkeyPatch,
    bad_port: Any,
) -> None:
    called = False

    def _fail_if_called(_port_filter: int | None = None) -> list[dict[str, Any]]:
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(admin_tools, "_list_listening_ports", _fail_if_called)

    reg = ToolRegistry()
    admin_tools.register_admin_tools(reg)
    res = await reg.execute("port_process_doctor", {"action": "list_ports", "port": bad_port, "pid": None}, ToolContext())

    assert not res.ok
    assert res.summary == "invalid port"
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert "65535" in payload["error"]
    assert not called


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_port", [None, 1, 8080, 65535])
async def test_port_process_doctor_list_ports_accepts_valid_ports(
    monkeypatch: pytest.MonkeyPatch,
    valid_port: int | None,
) -> None:
    seen: list[int | None] = []

    def _fake_list(port_filter: int | None = None) -> list[dict[str, Any]]:
        seen.append(port_filter)
        return []

    monkeypatch.setattr(admin_tools, "_list_listening_ports", _fake_list)

    reg = ToolRegistry()
    admin_tools.register_admin_tools(reg)
    res = await reg.execute("port_process_doctor", {"action": "list_ports", "port": valid_port, "pid": None}, ToolContext())

    assert res.ok
    assert seen == [valid_port]
    assert json.loads(res.output) == {"ok": True, "count": 0, "ports": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_pid", [True, False, 0, -42, "1234", 12.5, None])
async def test_port_process_doctor_kill_pid_rejects_invalid_and_bool_pid(
    monkeypatch: pytest.MonkeyPatch,
    bad_pid: Any,
) -> None:
    called = False

    def _fail_if_called(_pid: int) -> Any:
        nonlocal called
        called = True
        raise AssertionError("psutil.Process should not be called for invalid PID")

    monkeypatch.setattr(admin_tools.psutil, "Process", _fail_if_called)

    reg = ToolRegistry()
    admin_tools.register_admin_tools(reg)
    res = await reg.execute("port_process_doctor", {"action": "kill_pid", "port": None, "pid": bad_pid}, ToolContext())

    assert not res.ok
    assert res.summary == "invalid pid"
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert "Valid positive pid" in payload["error"]
    assert not called


@pytest.mark.asyncio
async def test_port_process_doctor_kill_pid_terminates_valid_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    terminated: list[int] = []

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def name(self) -> str:
            return "dummy_app.exe"

        def terminate(self) -> None:
            terminated.append(self.pid)

    monkeypatch.setattr(admin_tools.psutil, "Process", _FakeProcess)

    reg = ToolRegistry()
    admin_tools.register_admin_tools(reg)
    res = await reg.execute("port_process_doctor", {"action": "kill_pid", "port": None, "pid": 987654}, ToolContext())

    assert res.ok
    assert terminated == [987654]
    assert json.loads(res.output) == {
        "ok": True,
        "pid": 987654,
        "process": "dummy_app.exe",
        "action": "terminated",
    }
