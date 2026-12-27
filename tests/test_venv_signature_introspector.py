from __future__ import annotations

from pathlib import Path

from core.token_optimizer import TokenOptimizer
from core.tools.venv_signature_introspector import scan_venv_signatures


def _make_mock_venv(root: Path, pkg_name: str, source: str) -> Path:
    sp = root / ".venv" / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    dist = sp / f"{pkg_name}-1.0.0.dist-info"
    dist.mkdir(exist_ok=True)
    (dist / "METADATA").write_text(f"Name: {pkg_name}\nVersion: 1.0.0\n", encoding="utf-8")
    (dist / "top_level.txt").write_text(f"{pkg_name}\n", encoding="utf-8")
    pkg = sp / pkg_name
    pkg.mkdir(exist_ok=True)
    (pkg / "__init__.py").write_text(source, encoding="utf-8")
    return root / ".venv"


def test_scan_venv_signatures_and_drift_detection(tmp_path: Path) -> None:
    venv = _make_mock_venv(
        tmp_path,
        "driftpkg",
        "def alpha(x: int) -> int:\n    return x\n\n"
        "def beta() -> str:\n    return 'b'\n",
    )
    base = scan_venv_signatures(["driftpkg"], venv_path=venv)
    assert base["ok"] is True
    assert base["drift_detected"] is False
    assert base["cache_invalidation_recommended"] is False
    assert base["signature_count"] == 2
    assert len(base["fingerprint"]) == 64

    # Repeat scan with identical package -> no drift, same fingerprint
    same = scan_venv_signatures(["driftpkg"], venv_path=venv, baseline=base)
    assert same["drift_detected"] is False
    assert same["fingerprint"] == base["fingerprint"]

    # Mutate signature, remove beta, add gamma
    _make_mock_venv(
        tmp_path,
        "driftpkg",
        "def alpha(x: int, y: int = 0) -> int:\n    return x + y\n\n"
        "def gamma(flag: bool) -> bool:\n    return flag\n",
    )
    drifted = scan_venv_signatures(["driftpkg"], venv_path=venv, baseline=base)
    assert drifted["ok"] is True
    assert drifted["drift_detected"] is True
    assert drifted["cache_invalidation_recommended"] is True
    assert drifted["drift"]["added_symbols"] == ["driftpkg.gamma"]
    assert drifted["drift"]["removed_symbols"] == ["driftpkg.beta"]
    assert len(drifted["drift"]["changed_signatures"]) == 1
    assert drifted["drift"]["changed_signatures"][0]["symbol"] == "driftpkg.alpha"


def test_scan_venv_signatures_redacts_secrets(tmp_path: Path) -> None:
    venv = _make_mock_venv(
        tmp_path,
        "secpkg",
        "API_KEY = 'sk-supersecretkeyvalue1234567890'\n"
        "def connect(api_key: str = 'sk-anothersecretvalue1234567890') -> str:\n"
        "    \"\"\"Connect using Bearer abcdefghijklmnopqrstuvwxyz123.\"\"\"\n"
        "    return 'ok'\n",
    )
    res = scan_venv_signatures(["secpkg"], venv_path=venv)
    assert res["ok"] is True
    assert res["redacted_credential_count"] >= 1
    serialized = str(res)
    assert "sk-supersecretkeyvalue1234567890" not in serialized
    assert "sk-anothersecretvalue1234567890" not in serialized
    assert "abcdefghijklmnopqrstuvwxyz123" not in serialized


def test_token_optimizer_optimize_wires_venv_drift_and_clears_cache(tmp_path: Path) -> None:
    venv = _make_mock_venv(
        tmp_path,
        "optpkg",
        "def run_opt(n: int) -> int:\n    return n\n",
    )
    opt = TokenOptimizer(state_path=tmp_path / "tok.json")
    first = opt.optimize("hello", venv_packages=["optpkg"], venv_path=venv)
    assert "venv_signature_scan" in first
    assert first["venv_signature_scan"]["ok"] is True
    assert first["venv_signature_scan"]["drift_detected"] is False
    assert opt._cache.stats()["entries"] >= 1

    # Introduce drift and call optimize again -> cache cleared
    _make_mock_venv(
        tmp_path,
        "optpkg",
        "def run_opt(n: int, mode: str = 'fast') -> int:\n    return n\n",
    )
    second = opt.optimize("check status", venv_packages=["optpkg"], venv_path=venv)
    assert second["venv_signature_scan"]["drift_detected"] is True
    assert second["venv_signature_scan"]["cache_invalidation_recommended"] is True
    assert opt._cache.stats()["entries"] == 0
    assert opt._venv_sig_baseline["fingerprint"] == second["venv_signature_scan"]["fingerprint"]
