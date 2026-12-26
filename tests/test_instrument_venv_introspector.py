from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.venv_introspector import (
    extract_ast_api,
    find_site_packages,
    introspect_venv,
    list_installed_packages,
    normalize_dist_name,
    read_dist_metadata,
)
from core.tools.workspace import WorkspaceManager


def _create_dist_info(
    site_packages: Path,
    dist_name: str,
    version: str,
    summary: str,
    *,
    top_level: list[str] | None = None,
) -> Path:
    safe_dir = f"{dist_name.replace('-', '_')}-{version}.dist-info"
    dist_dir = site_packages / safe_dir
    dist_dir.mkdir(parents=True, exist_ok=True)
    meta = (
        f"Metadata-Version: 2.1\n"
        f"Name: {dist_name}\n"
        f"Version: {version}\n"
        f"Summary: {summary}\n"
        f"Requires-Python: >=3.10\n"
        f"Home-page: https://example.com/{dist_name}\n\n"
        f"Long description body that should not be parsed as headers.\n"
    )
    (dist_dir / "METADATA").write_text(meta, encoding="utf-8")
    if top_level is not None:
        (dist_dir / "top_level.txt").write_text("\n".join(top_level) + "\n", encoding="utf-8")
    return dist_dir


def _build_windows_venv(root: Path) -> Path:
    sp = root / ".venv" / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    return sp


def test_find_site_packages_windows_posix_and_direct(tmp_path: Path) -> None:
    win_root = tmp_path / "win_proj"
    win_sp = _build_windows_venv(win_root)
    assert find_site_packages(win_root) == win_sp.resolve()
    assert find_site_packages(win_root / ".venv") == win_sp.resolve()
    assert find_site_packages(win_sp) == win_sp.resolve()

    posix_root = tmp_path / "posix_proj"
    posix_sp = posix_root / ".venv" / "lib" / "python3.11" / "site-packages"
    posix_sp.mkdir(parents=True)
    assert find_site_packages(posix_root) == posix_sp.resolve()
    assert find_site_packages(posix_root / ".venv") == posix_sp.resolve()

    missing = tmp_path / "does_not_exist"
    assert find_site_packages(missing) is None


def test_ast_extraction_zero_exec_and_metadata_mapping(tmp_path: Path) -> None:
    sp = _build_windows_venv(tmp_path)
    _create_dist_info(sp, "demo-kit", "2.4.1", "Demo toolkit for AST tests", top_level=["demokit"])

    pkg_dir = sp / "demokit"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text(
        '"""Top-level demokit package docstring."""\n'
        'raise RuntimeError("MUST NOT EXECUTE")\n\n'
        'def _internal() -> None:\n'
        '    pass\n\n'
        'def connect(host: str, port: int = 8080) -> bool:\n'
        '    """Open a connection to host."""\n'
        '    return True\n\n'
        'async def fetch_async(url: str, *, timeout: float = 5.0) -> bytes:\n'
        '    """Fetch bytes asynchronously."""\n'
        '    return b""\n',
        encoding="utf-8",
    )
    (pkg_dir / "client.py").write_text(
        '"""Client module doc."""\n'
        'raise RuntimeError("MUST NOT EXECUTE SUBMODULE")\n\n'
        'class BaseClient:\n'
        '    pass\n\n'
        'class Client(BaseClient):\n'
        '    """HTTP client wrapper."""\n'
        '    def __init__(self, base_url: str) -> None:\n'
        '        """Initialize client."""\n'
        '    def _secret(self) -> None:\n'
        '        pass\n'
        '    @staticmethod\n'
        '    def fetch(path: str, retries: int = 3) -> dict[str, str]:\n'
        '        """Perform a GET request."""\n'
        '        return {}\n',
        encoding="utf-8",
    )

    assert normalize_dist_name("Demo_Kit.Core") == "demo-kit-core"
    meta = read_dist_metadata(sp / "demo_kit-2.4.1.dist-info")
    assert meta["name"] == "demo-kit"
    assert meta["version"] == "2.4.1"
    assert meta["top_level"] == ["demokit"]

    res = introspect_venv(package="demo-kit", venv_path=tmp_path)
    assert res["ok"] is True
    assert res["found"] is True
    assert res["metadata"]["version"] == "2.4.1"
    assert "demokit package docstring" in res["module_doc"]
    names = [s["name"] for s in res["symbols"]]
    assert names == ["connect", "fetch_async"]
    assert res["symbols"][0]["signature"] == "(host: str, port: int=8080) -> bool"
    assert res["symbols"][1]["kind"] == "async_function"

    sub = introspect_venv(package="demokit.client", symbol="Client.fetch", venv_path=tmp_path)
    assert sub["ok"] is True
    assert len(sub["symbols"]) == 1
    cls_sym = sub["symbols"][0]
    assert cls_sym["name"] == "Client"
    assert cls_sym["bases"] == ["BaseClient"]
    assert len(cls_sym["methods"]) == 1
    meth = cls_sym["methods"][0]
    assert meth["name"] == "fetch"
    assert meth["decorators"] == ["staticmethod"]
    assert meth["signature"] == "(path: str, retries: int=3) -> dict[str, str]"
    assert meth["doc"] == "Perform a GET request."

    with_priv = extract_ast_api(pkg_dir / "__init__.py", include_private=True)
    assert "_internal" in [s["name"] for s in with_priv["symbols"]]


def test_list_missing_and_extension_only(tmp_path: Path) -> None:
    sp = _build_windows_venv(tmp_path)
    _create_dist_info(sp, "alpha-lib", "1.0.0", "Alpha utilities", top_level=["alpha"])
    _create_dist_info(sp, "native-ext", "0.3.0", "Compiled C extension", top_level=["nativeext"])
    (sp / "alpha.py").write_text('def ping() -> str:\n    """Ping helper."""\n    return "pong"\n', encoding="utf-8")
    (sp / "nativeext.cp311-win_amd64.pyd").write_bytes(b"MZ")

    listed = list_installed_packages(sp)
    assert [p["name"] for p in listed] == ["alpha-lib", "native-ext"]

    filtered = introspect_venv(mode="list", package="alpha", venv_path=tmp_path)
    assert filtered["ok"] is True
    assert filtered["count"] == 1
    assert filtered["packages"][0]["name"] == "alpha-lib"

    ext = introspect_venv(package="nativeext", venv_path=tmp_path)
    assert ext["ok"] is True
    assert ext["found"] is True
    assert ext["extension_only"] is True
    assert ext["metadata"]["name"] == "native-ext"
    assert ext["symbols"] == []

    missing = introspect_venv(package="alpha_libs", venv_path=tmp_path)
    assert missing["ok"] is False
    assert missing["found"] is False
    assert "alpha-lib" in missing["suggestions"]

    bad_venv = introspect_venv(package="alpha", venv_path=tmp_path / "no_venv")
    assert bad_venv["ok"] is False
    assert bad_venv["found"] is False


def test_venv_introspect_registered_readonly_tool(tmp_path: Path) -> None:
    async def _run() -> None:
        sp = _build_windows_venv(tmp_path)
        _create_dist_info(sp, "sample-pkg", "0.1.0", "Sample package", top_level=["sample_pkg"])
        (sp / "sample_pkg.py").write_text(
            'def greet(name: str = "world") -> str:\n    """Return greeting."""\n    return f"hi {name}"\n',
            encoding="utf-8",
        )

        reg = ToolRegistry()
        register_code_intel_tools(reg)
        spec = reg.get("venv_introspect")
        assert spec is not None
        assert spec.tier == ToolTier.READ_ONLY
        assert spec.mutating is False
        assert spec.is_dev_tool is True

        ctx = ToolContext(
            workspace_manager=WorkspaceManager({"proj": tmp_path}, default_workspace="proj", project_root=tmp_path)
        )
        res_ws = await reg.execute("venv_introspect", {"package": "sample-pkg", "workspace": "proj"}, ctx)
        assert res_ws.ok is True
        payload = json.loads(res_ws.output)
        assert payload["ok"] is True
        assert payload["symbols"][0]["name"] == "greet"
        assert payload["symbols"][0]["signature"] == "(name: str='world') -> str"

        res_list = await reg.execute("venv_introspect", {"mode": "list", "venv_path": str(sp)}, ctx)
        assert res_list.ok is True
        list_payload = json.loads(res_list.output)
        assert list_payload["count"] == 1
        assert list_payload["packages"][0]["name"] == "sample-pkg"

    asyncio.run(_run())
