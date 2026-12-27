from __future__ import annotations

import json
from pathlib import Path

from core.tools.lab_bench import run_lab_experiment
from core.tools.venv_ast_signature_hook import extract_venv_api_signatures


def _build_synthetic_venv(tmp_path: Path) -> Path:
    sp = tmp_path / ".venv" / "Lib" / "site-packages"
    dist = sp / "sample_api-1.2.3.dist-info"
    pkg = sp / "sample_api"
    dist.mkdir(parents=True)
    pkg.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: sample-api\nVersion: 1.2.3\nSummary: Sample API pkg\n",
        encoding="utf-8",
    )
    (dist / "top_level.txt").write_text("sample_api\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        '"""Sample API package with key sk-live1234567890abcdef."""\n\n'
        'API_KEY = "supersecret123456"\n'
        'GOOGLE_KEY = "AIzaSyDummyKey12345678901234"\n\n'
        "def compute(x: int, *, scale: float = 2.0) -> float:\n"
        '    """Scale an integer value."""\n'
        "    return x * scale\n\n"
        'async def connect(host: str, token: str = "my_secret_tok_999") -> bool:\n'
        '    """Open connection with redacted default token."""\n'
        "    return bool(host and token)\n\n"
        "class Client:\n"
        '    """HTTP-like client."""\n'
        '    def __init__(self, base_url: str, api_key: str = "sk-live1234567890abcdef") -> None:\n'
        "        self.base_url = base_url\n"
        "        self.api_key = api_key\n\n"
        "    def fetch(self, path: str, timeout: float = 5.0) -> dict[str, str]:\n"
        '        """Fetch endpoint."""\n'
        '        return {"url": self.base_url + path}\n',
        encoding="utf-8",
    )
    return sp


def test_extract_venv_api_signatures_and_redaction(tmp_path: Path) -> None:
    _build_synthetic_venv(tmp_path)
    res = extract_venv_api_signatures(package="sample_api", venv_path=tmp_path)
    assert res["ok"] is True
    assert res["found"] is True
    assert res["signature_count"] >= 4
    assert res["redacted_credential_count"] >= 2

    raw_json = json.dumps(res)
    for secret in ("sk-live1234567890abcdef", "AIzaSyDummyKey12345678901234", "supersecret123456", "my_secret_tok_999"):
        assert secret not in raw_json
    assert "[REDACTED]" in raw_json

    by_qual = {s["qualname"]: s for s in res["signatures"]}
    assert "sample_api.compute" in by_qual
    assert by_qual["sample_api.compute"]["is_async"] is False
    assert "-> float" in by_qual["sample_api.compute"]["signature"]
    assert "sample_api.connect" in by_qual
    assert by_qual["sample_api.connect"]["is_async"] is True
    assert "sample_api.Client.fetch" in by_qual


def test_extract_venv_api_signatures_class_method_filter(tmp_path: Path) -> None:
    _build_synthetic_venv(tmp_path)
    res = extract_venv_api_signatures(package="sample_api", symbol="Client.fetch", venv_path=tmp_path)
    assert res["ok"] is True
    assert [s["qualname"] for s in res["signatures"]] == ["sample_api.Client.fetch"]


def test_extract_venv_api_signatures_blocks_env_path(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.local"
    env_file.write_text("API_KEY=secret123456\n", encoding="utf-8")
    res = extract_venv_api_signatures(package="sample_api", venv_path=env_file)
    assert res["ok"] is False
    assert ".env" in res["error"]


def test_run_lab_experiment_calls_venv_hook_before_execution(tmp_path: Path) -> None:
    _build_synthetic_venv(tmp_path)
    profile_res = run_lab_experiment(
        "profile",
        workspace_root=tmp_path,
        data=[{"a": 1}, {"a": 2}],
        venv_package="sample_api",
    )
    assert profile_res["ok"] is True
    assert "venv_signatures" in profile_res
    assert profile_res["venv_signatures"]["ok"] is True
    assert profile_res["venv_signatures"]["signature_count"] >= 4
    assert "sk-live1234567890abcdef" not in json.dumps(profile_res)

    sig_res = run_lab_experiment(
        "venv_signatures",
        workspace_root=tmp_path,
        venv_package="sample_api",
        venv_symbol="compute",
    )
    assert sig_res["ok"] is True
    assert sig_res["mode"] == "venv_signatures"
    assert [s["name"] for s in sig_res["signatures"]] == ["compute"]

    plain_stats = run_lab_experiment("stats", workspace_root=tmp_path, values=[1, 2, 3, 4])
    assert plain_stats["ok"] is True
    assert "venv_signatures" not in plain_stats
