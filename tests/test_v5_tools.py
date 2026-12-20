from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from core.bus import EventBus
from core.tools.artifact_tools import ArtifactStore, register_artifact_tools
from core.tools.catastrophic_fuse import catastrophic_delete_tier_resolver, is_catastrophic_command
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.fs_tools import register_fs_tools
from core.tools.mcp_client import (
    MCPClientManager,
    MCPServerConfig,
    parse_mcp_servers,
    register_mcp_tools,
)
from core.tools.python_interpreter import PythonInterpreterManager, register_python_interpreter_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier, normalize_openai_schema


# ---------------------------------------------------------------------------
# 1. python_exec: Persistent State, Expr Repr, Figure Capture, publish_artifact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_python_exec_stateful_repr_figure_and_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import core.tools.python_interpreter as py_mod

    mgr = PythonInterpreterManager()
    monkeypatch.setattr(py_mod, "_INTERPRETER_MGR", mgr)
    reg = ToolRegistry()
    register_python_interpreter_tools(reg)

    emitted_artifacts: list[dict[str, Any]] = []
    ctx = ToolContext(
        thread_id="py_test_thread",
        active_workspace_path=str(tmp_path),
        on_artifact=lambda payload: emitted_artifacts.append(dict(payload)),
    )
    try:
        # 1) Stateful execution: define variable + print + trailing expression
        r1 = await reg.execute("python_exec", {"code": "x = 21\nprint('hello_py')\nx * 2"}, ctx)
        assert r1.ok, r1.output
        d1 = json.loads(r1.output)
        assert "hello_py" in d1["stdout"]
        assert d1["result"] == "42"

        # 2) Subsequent call in same thread retains `x`
        r2 = await reg.execute("python_exec", {"code": "x + 8"}, ctx)
        assert r2.ok, r2.output
        assert json.loads(r2.output)["result"] == "29"

        # 3) PIL figure capture + publish_artifact() forwarding to ctx.on_artifact
        code_img_art = (
            "from PIL import Image\n"
            "img = Image.new('RGB', (48, 32), (120, 80, 220))\n"
            "publish_artifact('graph TD; A-->B;', title='Demo Chart', kind='mermaid')\n"
            "img\n"
        )
        r3 = await reg.execute("python_exec", {"code": code_img_art}, ctx)
        assert r3.ok, r3.output
        assert r3.image_b64 is not None
        decoded = Image.open(io.BytesIO(base64.b64decode(r3.image_b64)))
        assert decoded.size == (48, 32)
        assert len(emitted_artifacts) == 1
        assert emitted_artifacts[0]["title"] == "Demo Chart"
        assert emitted_artifacts[0]["kind"] == "mermaid"

        # 4) Reset clears namespace
        r4 = await reg.execute("python_exec", {"code": "'x' in globals()", "reset_session": True}, ctx)
        assert r4.ok, r4.output
        assert json.loads(r4.output)["result"] == "False"
    finally:
        await mgr.shutdown_all()


# ---------------------------------------------------------------------------
# 2. artifact_publish -> on_artifact, Versioning, save_path, EventBus Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_publish_versioning_save_path_and_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import core.tools.artifact_tools as art_mod

    store = ArtifactStore()
    monkeypatch.setattr(art_mod, "_GLOBAL_ARTIFACT_STORE", store)
    reg = ToolRegistry()
    register_artifact_tools(reg)

    callbacks: list[dict[str, Any]] = []
    ctx = ToolContext(
        thread_id="art_t1",
        active_workspace_path=str(tmp_path),
        on_artifact=lambda payload: callbacks.append(dict(payload)),
    )

    r1 = await reg.execute(
        "artifact_publish",
        {
            "title": "Architecture",
            "kind": "mermaid",
            "content": "flowchart LR\n  A --> B",
            "artifact_id": "arch-1",
            "save_path": "docs/arch.mmd",
        },
        ctx,
    )
    assert r1.ok, r1.output
    d1 = json.loads(r1.output)
    assert d1["version"] == 1
    assert (tmp_path / "docs" / "arch.mmd").read_text(encoding="utf-8") == "flowchart LR\n  A --> B"
    assert len(callbacks) == 1 and callbacks[0]["version"] == 1

    # Republish same artifact_id bumps version to 2
    r2 = await reg.execute(
        "artifact_publish",
        {
            "title": "Architecture v2",
            "kind": "mermaid",
            "content": "flowchart LR\n  A --> B --> C",
            "artifact_id": "arch-1",
        },
        ctx,
    )
    assert r2.ok
    assert json.loads(r2.output)["version"] == 2
    assert len(callbacks) == 2 and callbacks[1]["version"] == 2

    # Without on_artifact callback, emits to EventBus topic "chat.artifact"
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    bus_events: list[dict[str, Any]] = []
    bus.subscribe("chat.artifact", lambda ev: bus_events.append(dict(ev.payload)))
    r3 = await reg.execute(
        "artifact_publish",
        {"title": "Table", "kind": "markdown", "content": "| K | V |\n|---|---|\n| a | 1 |"},
        ToolContext(thread_id="art_t2", bus=bus),
    )
    await bus.drain()
    assert r3.ok
    assert len(bus_events) == 1
    assert bus_events[0]["title"] == "Table"
    await bus.shutdown()


# ---------------------------------------------------------------------------
# 3. fs_edit: CRLF/LF/BOM Preservation & Atomic Multi-File Edit + Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fs_edit_preserves_crlf_lf_bom_and_atomic_multifile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = ToolRegistry()
    register_fs_tools(reg)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    # CRLF + UTF-8 BOM file
    crlf_file = tmp_path / "win_bom.py"
    crlf_file.write_bytes(b"\xef\xbb\xbfa = 1\r\nb = 2\r\n")
    # LF file
    lf_file = tmp_path / "unix.py"
    lf_file.write_bytes(b"x = 10\ny = 20\n")

    # Atomic multi-file edit across both files
    r_multi = await reg.execute(
        "fs_edit",
        {
            "files": [
                {"path": "win_bom.py", "target": "b = 2", "replacement": "b = 200"},
                {"path": "unix.py", "target": "y = 20", "replacement": "y = 200"},
            ]
        },
        ctx,
    )
    assert r_multi.ok, r_multi.output
    assert crlf_file.read_bytes() == b"\xef\xbb\xbfa = 1\r\nb = 200\r\n"
    assert lf_file.read_bytes() == b"x = 10\ny = 200\n"

    # Atomic rollback if second file edit fails (target not found): first file MUST remain untouched
    r_fail = await reg.execute(
        "fs_edit",
        {
            "files": [
                {"path": "win_bom.py", "target": "a = 1", "replacement": "a = 999"},
                {"path": "unix.py", "target": "NON_EXISTENT", "replacement": "oops"},
            ]
        },
        ctx,
    )
    assert not r_fail.ok
    assert crlf_file.read_bytes() == b"\xef\xbb\xbfa = 1\r\nb = 200\r\n"

    # Atomic cross-file rollback on self-repo Python syntax failure
    import core.tools.fs_tools as fs_mod

    monkeypatch.setattr(fs_mod, "is_in_self_repo", lambda _p: True)
    r_syn_fail = await reg.execute(
        "fs_edit",
        {
            "files": [
                {"path": "win_bom.py", "target": "a = 1", "replacement": "a = 777"},
                {"path": "unix.py", "target": "x = 10", "replacement": "def broken(:\n"},
            ]
        },
        ctx,
    )
    assert not r_syn_fail.ok
    assert crlf_file.read_bytes() == b"\xef\xbb\xbfa = 1\r\nb = 200\r\n"
    assert lf_file.read_bytes() == b"x = 10\ny = 200\n"


# ---------------------------------------------------------------------------
# 4. code_search Context Lines (rg --json) & code_symbols read_symbol
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_code_search_rg_context_lines_and_read_symbol(tmp_path: Path) -> None:
    sample = tmp_path / "calc.py"
    sample.write_text(
        "HEADER = 1\n"
        "\n"
        "def compute_answer(n: int) -> int:\n"
        "    # MAGIC_NEEDLE_LINE\n"
        "    return n * 2\n"
        "\n"
        "FOOTER = 2\n",
        encoding="utf-8",
    )
    cs_sample = tmp_path / "App.cs"
    cs_sample.write_text(
        "public class WidgetService {\n"
        "    public int GetCount() {\n"
        "        return 42;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    reg = ToolRegistry()
    register_code_intel_tools(reg)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    # code_search with context_lines=1 (exercises ripgrep --json context events when rg is installed)
    r_search = await reg.execute(
        "code_search",
        {"path": str(tmp_path), "pattern": "MAGIC_NEEDLE_LINE", "context_lines": 1},
        ctx,
    )
    assert r_search.ok, r_search.output
    sd = json.loads(r_search.output)
    assert sd["count"] == 1
    hit = sd["hits"][0]
    assert hit["line"] == 4
    if shutil.which("rg"):
        assert sd["engine"] == "rg"
    ctx_txt = "\n".join(str(x) for x in hit.get("context", []))
    assert "def compute_answer" in ctx_txt
    assert "return n * 2" in ctx_txt

    # code_symbols mode="read_symbol" extracts full numbered body
    r_sym = await reg.execute(
        "code_symbols",
        {"path": str(sample), "mode": "read_symbol", "symbol": "compute_answer"},
        ctx,
    )
    assert r_sym.ok, r_sym.output
    assert "return n * 2" in r_sym.output

    # C# symbol extraction works too
    r_cs = await reg.execute("code_symbols", {"path": str(cs_sample), "mode": "outline"}, ctx)
    assert r_cs.ok, r_cs.output
    cs_names = {s["name"] for s in json.loads(r_cs.output)["symbols"]}
    assert "WidgetService" in cs_names


# ---------------------------------------------------------------------------
# 5. normalize_openai_schema Preserves Explicit required & Omits Nullable Optionals
# ---------------------------------------------------------------------------


def test_normalize_openai_schema_preserves_optional_args() -> None:
    raw = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "start_line": {"type": ["integer", "null"]},
            "encoding": {"type": "string", "default": "utf-8"},
            "limit": {"type": ["integer", "null"]},
        },
        "required": ["path"],
    }
    norm = normalize_openai_schema(raw)
    assert norm["required"] == ["path"]
    assert norm["additionalProperties"] is False

    # Without explicit required, only non-nullable/non-defaulted keys are required
    inferred = normalize_openai_schema(
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": ["integer", "null"]},
                "case_sensitive": {"type": "boolean", "default": False},
            },
        }
    )
    assert inferred["required"] == ["query"]


# ---------------------------------------------------------------------------
# 6. catastrophic_fuse Compound-Command Splitting & fs_ops Delete Resolver
# ---------------------------------------------------------------------------


def test_catastrophic_fuse_compound_commands_and_fs_ops(tmp_path: Path) -> None:
    # Compound shell commands hiding recursive root wipe MUST be caught
    for bad in (
        "echo hi && rm -rf /",
        "git status; Remove-Item -Recurse -Force C:\\Windows",
        "dir || rmdir /s /q C:\\Users",
        "echo ok\nFormat-Volume -DriveLetter C -Force",
    ):
        cat, reason = is_catastrophic_command(bad)
        assert cat is True, f"Missed compound catastrophic command: {bad}"
        assert reason

    # Safe compound commands MUST pass
    for good in (
        f"echo hi && Remove-Item -Recurse -Force '{tmp_path / 'build'}'",
        "git status && pytest -q",
        "dir C:\\Windows && echo done",
    ):
        cat, reason = is_catastrophic_command(good)
        assert cat is False, f"False positive on {good}: {reason}"

    # fs_ops delete tier resolver: catastrophic path escalates to APPROVAL_REQUIRED, normal path is SAFE_WRITE
    assert catastrophic_delete_tier_resolver({"action": "delete", "path": "C:\\Windows"}) == ToolTier.APPROVAL_REQUIRED
    assert catastrophic_delete_tier_resolver({"action": "delete", "path": str(tmp_path / "foo.txt")}) == ToolTier.SAFE_WRITE
    assert catastrophic_delete_tier_resolver({"action": "mkdir", "path": "C:\\Windows"}) == ToolTier.SAFE_WRITE


# ---------------------------------------------------------------------------
# 7. mcp_manage + data/mcp_servers.json Boot Merge + Double-Underscore Unregister
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_manage_boot_merge_and_double_underscore_unregister(tmp_path: Path) -> None:
    servers_json = tmp_path / "mcp_servers.json"
    cache_json = tmp_path / "mcp_cache.json"

    mgr = MCPClientManager([], cache_path=cache_json, servers_json_path=servers_json)
    reg = ToolRegistry()
    register_mcp_tools(reg, mgr)
    ctx = ToolContext(registry=reg, mcp_manager=mgr)

    # list_presets & status
    r_p = await reg.execute("mcp_manage", {"action": "list_presets"}, ctx)
    assert r_p.ok and any(p["id"] == "github" for p in json.loads(r_p.output)["presets"])

    # Add custom server (persists to servers_json)
    mgr.add_custom_server(name="demo_srv", command="echo", args=("hi",))
    assert servers_json.is_file()

    # Boot-time parse_mcp_servers merges persisted JSON automatically
    boot_loaded = parse_mcp_servers({"mcp": {"servers": []}}, servers_json_path=servers_json)
    assert any(s.name == "demo_srv" for s in boot_loaded)

    # Register fake MCP tools under mcp__demo_srv__ and remove via mcp_manage
    mgr._register_server_tools(
        reg,
        mgr.configured_servers["demo_srv"],
        [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object", "properties": {}}}],
    )
    assert reg.get("mcp__demo_srv__ping") is not None

    r_rm = await reg.execute("mcp_manage", {"action": "remove", "name": "demo_srv"}, ctx)
    assert r_rm.ok
    assert reg.get("mcp__demo_srv__ping") is None
    assert "demo_srv" not in mgr.configured_servers
