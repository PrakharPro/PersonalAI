from __future__ import annotations

import json
from pathlib import Path

from core.synapses import venv_lab_bench_synapse
from core.tools.lab_bench import run_lab_experiment

_SAMPLE_KEY = "sk-1234567890abcdef123456"
_SAMPLE_JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
_SAMPLE_BEARER = "tok_abcdef1234567890xyz"
_SAMPLE_PASSWORD = "ultra_secret_password_99"


def _make_fake_venv(root: Path) -> Path:
    sp = root / ".venv" / "Lib" / "site-packages"
    pkg_dir = sp / "widgetlib"
    dist_dir = sp / "widgetlib-2.1.0.dist-info"
    pkg_dir.mkdir(parents=True)
    dist_dir.mkdir(parents=True)
    (dist_dir / "METADATA").write_text(
        "\n".join([
            "Metadata-Version: 2.1",
            "Name: widgetlib",
            "Version: 2.1.0",
            f"Summary: Widget helper Authorization: Bearer {_SAMPLE_BEARER}",
            "",
        ]),
        encoding="utf-8",
    )
    (dist_dir / "top_level.txt").write_text("widgetlib\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        f'"""Widget library.\n\nAPI_KEY={_SAMPLE_KEY}\nJWT={_SAMPLE_JWT}\n"""\n\n'
        f'def build_widget(name: str, count: int = 1) -> dict:\n'
        f'    """Build widget. password={_SAMPLE_PASSWORD}"""\n'
        f'    return {{"name": name, "count": count}}\n\n'
        f'async def fetch_widget(widget_id: int) -> str:\n'
        f'    """Async fetch widget."""\n'
        f'    return str(widget_id)\n\n'
        f'class WidgetClient:\n'
        f'    """Client for widgets."""\n'
        f'    def __init__(self, endpoint: str) -> None:\n'
        f'        self.endpoint = endpoint\n\n'
        f'    def ping(self, timeout: float = 1.0) -> bool:\n'
        f'        """Check connectivity."""\n'
        f'        return True\n',
        encoding="utf-8",
    )
    return root / ".venv"


def test_synapse_extracts_ast_api_and_metadata_with_redaction(tmp_path: Path) -> None:
    venv_dir = _make_fake_venv(tmp_path)
    syn = venv_lab_bench_synapse.VenvLabBenchSynapse()

    report = syn.introspect_venv_for_experiment(package="widgetlib", venv_path=venv_dir)
    assert report["ok"] is True
    assert report["found"] is True
    assert report["metadata"]["name"] == "widgetlib"
    assert report["metadata"]["version"] == "2.1.0"
    assert report["counts"]["function"] == 1
    assert report["counts"]["async_function"] == 1
    assert report["counts"]["class"] == 1
    assert report["counts"]["method"] == 2
    assert "widgetlib.build_widget" in report["signature_index"]
    assert "widgetlib.WidgetClient.ping" in report["signature_index"]
    assert syn.total_runs == 1
    assert syn.total_packages_inspected == 1
    assert syn.total_symbols_extracted == report["signature_count"]

    serialized = json.dumps(report)
    for secret in (_SAMPLE_KEY, _SAMPLE_JWT, _SAMPLE_BEARER, _SAMPLE_PASSWORD):
        assert secret not in serialized


def test_lab_bench_venv_introspect_mode_and_experiment_enrichment(tmp_path: Path) -> None:
    venv_dir = _make_fake_venv(tmp_path)

    direct = run_lab_experiment(
        "venv_introspect",
        workspace_root=tmp_path,
        venv_package="widgetlib",
        venv_path=venv_dir,
    )
    assert direct["ok"] is True
    assert direct["mode"] == "venv_introspect"
    assert direct["metadata"]["version"] == "2.1.0"
    assert "widgetlib.fetch_widget" in direct["signature_index"]

    stats_res = run_lab_experiment(
        "stats",
        workspace_root=tmp_path,
        values=[10, 20, 30],
        venv_package="widgetlib",
        venv_path=venv_dir,
    )
    assert stats_res["ok"] is True
    assert stats_res["mean"] == 20.0
    assert stats_res["venv_introspection"]["ok"] is True
    assert stats_res["venv_introspection"]["metadata"]["name"] == "widgetlib"
    assert stats_res["venv_introspection"]["signature_count"] == direct["signature_count"]

    serialized = json.dumps(stats_res)
    for secret in (_SAMPLE_KEY, _SAMPLE_JWT, _SAMPLE_BEARER, _SAMPLE_PASSWORD):
        assert secret not in serialized


def test_synapse_list_mode_symbol_filter_missing_suggestions_and_env_block(tmp_path: Path) -> None:
    venv_dir = _make_fake_venv(tmp_path)

    listed = venv_lab_bench_synapse.introspect_venv_for_experiment(venv_path=venv_dir)
    assert listed["ok"] is True
    assert listed["mode"] == "list"
    assert listed["count"] >= 1
    assert any(p["name"] == "widgetlib" for p in listed["packages"])

    method_only = venv_lab_bench_synapse.introspect_venv_for_experiment(
        package="widgetlib",
        symbol="WidgetClient.ping",
        venv_path=venv_dir,
    )
    func_only = venv_lab_bench_synapse.introspect_venv_for_experiment(
        package="widgetlib",
        symbol="build_widget",
        venv_path=venv_dir,
    )
    assert method_only["ok"] is True and func_only["ok"] is True
    assert "widgetlib.WidgetClient.ping" in method_only["signature_index"]
    assert "widgetlib.build_widget" not in method_only["signature_index"]
    assert "widgetlib.build_widget" in func_only["signature_index"]
    assert "widgetlib.WidgetClient.ping" not in func_only["signature_index"]

    missing = venv_lab_bench_synapse.introspect_venv_for_experiment(
        package="widgetlb",
        venv_path=venv_dir,
    )
    assert missing["ok"] is False
    assert missing["found"] is False
    assert "widgetlib" in missing["suggestions"]

    blocked = venv_lab_bench_synapse.introspect_venv_for_experiment(
        package="widgetlib",
        venv_path=tmp_path / ".env",
    )
    assert blocked["ok"] is False
    assert blocked["mode"] == "error"
    assert ".env" in blocked["error"]
