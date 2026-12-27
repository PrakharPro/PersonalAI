from __future__ import annotations

import json
from pathlib import Path

from core.tools import venv_redacted_sense as redacted_sense
from core.tools.lab_bench import run_lab_experiment

_OPENAI_KEY = "sk-proj-1234567890abcdefghij1234"
_GOOGLE_KEY = "AIzaSyA12345678901234567890abcd"
_GH_TOKEN = "ghp_1234567890abcdef1234567890"
_AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
_JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
_BEARER = "bearer_secret_token_987654"
_ENV_VAL = "super_env_secret_value_42"
_DB_PASS = "db_hunter2_secret"
_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"


def test_scan_and_redact_all_categories_and_idempotency() -> None:
    payload = {
        "env": f"export OPENAI_API_KEY={_OPENAI_KEY}\nDATABASE_URL=postgres://admin:{_DB_PASS}@db.local/app\nSECRET_KEY={_ENV_VAL}",
        "auth": f"Authorization: Bearer {_BEARER}",
        "jwt": _JWT,
        "provider_keys": f"{_GOOGLE_KEY} {_GH_TOKEN} {_AWS_KEY}",
        "cli": f"--password {_DB_PASS} --api-key={_OPENAI_KEY}",
        "pem": _PEM,
        "password": "plain_dict_password",
        "api_key": "raw_dict_api_key",
        "benign": {"status": "ok", "flag": True, "ref": "os.getenv('API_KEY')", "template": "${TOKEN}"},
        "items": ("ok", f"passwd={_DB_PASS}"),
    }
    original_env = payload["env"]

    redacted, summary = redacted_sense.scan_and_redact_with_report(payload)
    assert payload["env"] == original_env
    assert summary.clean is False
    assert summary.redacted_count >= 10
    assert "env_secret" in summary.categories
    assert "bearer_token" in summary.categories
    assert "jwt" in summary.categories
    assert "api_key" in summary.categories
    assert "password" in summary.categories
    assert "private_key" in summary.categories

    serialized = json.dumps(redacted)
    for secret in (_OPENAI_KEY, _GOOGLE_KEY, _GH_TOKEN, _AWS_KEY, _JWT, _BEARER, _ENV_VAL, _DB_PASS, "plain_dict_password", "raw_dict_api_key", "MIIEowIBAAKCAQEA"):
        assert secret not in serialized
    assert redacted["benign"] == {"status": "ok", "flag": True, "ref": "os.getenv('API_KEY')", "template": "${TOKEN}"}
    assert redacted["password"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert isinstance(redacted["items"], tuple)

    second_pass, second_summary = redacted_sense.scan_and_redact_with_report(redacted)
    assert second_pass == redacted
    assert second_summary.clean is True
    assert second_summary.redacted_count == 0


def test_lab_bench_run_experiment_redacts_venv_and_inline_outputs(tmp_path: Path) -> None:
    sp = tmp_path / ".venv" / "Lib" / "site-packages"
    pkg_dir = sp / "redtestpkg"
    dist_dir = sp / "redtestpkg-0.1.0.dist-info"
    pkg_dir.mkdir(parents=True)
    dist_dir.mkdir(parents=True)
    (dist_dir / "METADATA").write_text(
        "\n".join([
            "Metadata-Version: 2.1",
            "Name: redtestpkg",
            "Version: 0.1.0",
            f"Summary: Token Bearer {_BEARER} and key {_GH_TOKEN}",
            "",
        ]),
        encoding="utf-8",
    )
    (dist_dir / "top_level.txt").write_text("redtestpkg\n", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        f'def connect(url: str = "postgres://u:{_DB_PASS}@h/db") -> str:\n'
        f'    """JWT {_JWT}\n    SECRET_KEY={_ENV_VAL}\n    """\n'
        f'    return url\n',
        encoding="utf-8",
    )

    intro_res = run_lab_experiment(
        "venv_introspect",
        workspace_root=tmp_path,
        venv_package="redtestpkg",
        venv_path=tmp_path / ".venv",
    )
    assert intro_res["ok"] is True
    intro_json = json.dumps(intro_res)
    for secret in (_BEARER, _GH_TOKEN, _DB_PASS, _JWT, _ENV_VAL):
        assert secret not in intro_json
    assert "[REDACTED]" in intro_json

    profile_res = run_lab_experiment(
        "profile",
        workspace_root=tmp_path,
        data=[{"note": f"Authorization: Bearer {_BEARER}", "password": _DB_PASS, "env": f"API_KEY={_OPENAI_KEY}"}],
    )
    assert profile_res["ok"] is True
    profile_json = json.dumps(profile_res)
    for secret in (_BEARER, _DB_PASS, _OPENAI_KEY):
        assert secret not in profile_json
    assert "[REDACTED]" in profile_json

    regex_res = run_lab_experiment(
        "regex",
        workspace_root=tmp_path,
        samples=[f"jwt={_JWT}", f"key={_GOOGLE_KEY}", f"password={_DB_PASS}"],
        pattern=r".+",
    )
    assert regex_res["ok"] is True
    regex_json = json.dumps(regex_res)
    for secret in (_JWT, _GOOGLE_KEY, _DB_PASS):
        assert secret not in regex_json
    assert "[REDACTED]" in regex_json
