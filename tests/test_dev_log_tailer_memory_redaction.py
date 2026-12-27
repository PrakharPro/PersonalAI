from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from core.memory import MemoryStore
from core.recall import TemporalRecallEngine
from core.synapses.dev_log_tailer_memory_synapse import (
    ingest_redacted_tailer_signals,
    redact_devlog_secret_text,
    redact_tailer_signal,
    sanitize_consolidation_record,
)


def _dump_recall_rows(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT app_name, window_title, url, content FROM recall_snapshots"
        ).fetchall()
        return "\n".join(" | ".join(str(c) for c in row) for row in rows)
    finally:
        conn.close()


def _dump_memory_rows(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT category, content, metadata FROM memories").fetchall()
        return "\n".join(" | ".join(str(c) for c in row) for row in rows)
    finally:
        conn.close()


def test_recall_ingests_workspace_dev_log_and_persists_once(tmp_path: Path) -> None:
    src_file = tmp_path / "app" / "db.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("def connect():\n    raise TimeoutError('connection timeout waiting for pool')\n", encoding="utf-8")
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "auth.py").write_text("def verify():\n    raise RuntimeError('auth boom')\n", encoding="utf-8")
    (app_dir / "cfg.py").write_text("def load():\n    raise ValueError('bad env')\n", encoding="utf-8")
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "dev.log"
    log_file.write_text(
        "2026-12-27T10:00:00Z INFO starting server\n"
        "Traceback (most recent call last):\n"
        '  File "app/db.py", line 88, in connect\n'
        "TimeoutError: connection timeout waiting for pool\n",
        encoding="utf-8",
    )

    mem_db = tmp_path / "memory.db"
    rec_db = tmp_path / "recall.db"
    store = MemoryStore(mem_db)
    store.initialize()
    engine = TemporalRecallEngine(rec_db, workspace_root=tmp_path, memory_store=store)
    try:
        hits = engine.recall("connection timeout", kind="terminal", since_hours=1.0)
        assert len(hits) == 1
        assert "TimeoutError" in hits[0]["window_title"]
        assert "connection timeout waiting for pool" in hits[0]["content"]

        report = engine._last_dev_log_ingest_report
        assert report["ok"] is True
        assert report["ingested_count"] == 1
        assert report["memory_writes"] == 1
        assert hits[0]["dev_log_tailer"]["ok"] is True
        assert hits[0]["dev_log_tailer"]["ingested_count"] == 1
        assert hits[0]["dev_log_tailer"]["memory_writes"] == 1

        mem_hits = store.search_memories("connection timeout")
        assert len(mem_hits) >= 1
        assert any(m["category"] == "session_logs" for m in mem_hits)

        # Calling recall() a second time must not duplicate snapshots or memories.
        hits_again = engine.recall("connection timeout", kind="terminal", since_hours=1.0)
        assert len(hits_again) == 1
        report_again = engine._last_dev_log_ingest_report
        assert report_again["ingested_count"] == 0
        assert report_again["memory_writes"] == 0
        assert hits_again[0]["dev_log_tailer"]["ingested_count"] == 0
        assert hits_again[0]["dev_log_tailer"]["memory_writes"] == 0
    finally:
        engine.close()
        store.close()


def test_secret_redaction_strips_keys_tokens_env_passwords_and_pem(tmp_path: Path) -> None:
    openai_key = "sk-proj-1234567890abcdefghijklmnop"
    google_key = "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456"
    github_key = "ghp_1234567890abcdef1234567890ab"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    nvapi_key = "nvapi-1234567890abcdef1234"
    jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    bearer_tok = "tok_live_supersecret_987654321"
    env_openai = "env_openai_secret_val_456"
    env_db = "postgres://admin:envdbpass@db.internal:5432/prod"
    env_jwt = "jwt_signing_secret_xyz"
    inline_auth = "inline_auth_tok_321"
    pw_val = "supersecretpass123"
    passwd_val = "db_pass_999"
    url_pw = "pgpass123"
    pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"

    all_secrets = [
        openai_key,
        google_key,
        github_key,
        aws_key,
        nvapi_key,
        jwt_tok,
        bearer_tok,
        env_openai,
        env_db,
        env_jwt,
        inline_auth,
        pw_val,
        passwd_val,
        url_pw,
        pem_body,
    ]

    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "auth.py").write_text("def verify():\n    raise RuntimeError('auth boom')\n", encoding="utf-8")
    (app_dir / "cfg.py").write_text("def load():\n    raise ValueError('bad env')\n", encoding="utf-8")
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "secrets.log").write_text(
        "Traceback (most recent call last):\n"
        '  File "app/auth.py", line 14, in verify\n'
        f"RuntimeError: auth boom {openai_key} {google_key} {github_key} {aws_key} {nvapi_key} "
        f"Authorization: Bearer {bearer_tok} jwt={jwt_tok} "
        f"password={pw_val} passwd=\"{passwd_val}\" postgres://admin:{url_pw}@db:5432/app "
        f"AUTH_TOKEN={inline_auth}\n",
        encoding="utf-8",
    )

    explicit_signal: dict[str, Any] = {
        "runtime": "python",
        "exception_type": "ConfigError",
        "message": f"bad env OPENAI_API_KEY={env_openai}",
        "top_frame": "app/cfg.py:7 in load",
        "log_path": str(log_dir / "cfg.log"),
        "snippet": (
            f"OPENAI_API_KEY={env_openai}\n"
            f"DATABASE_URL={env_db}\n"
            f'export JWT_SECRET="{env_jwt}"\n'
            f"-----BEGIN RSA PRIVATE KEY-----\n{pem_body}\n-----END RSA PRIVATE KEY-----\n"
        ),
        "frames": [f"app/cfg.py:7 in load with Bearer {bearer_tok}"],
    }

    mem_db = tmp_path / "memory.db"
    rec_db = tmp_path / "recall.db"
    store = MemoryStore(mem_db)
    store.initialize()
    engine = TemporalRecallEngine(rec_db, workspace_root=tmp_path, memory_store=store)
    try:
        explicit_report = ingest_redacted_tailer_signals(
            engine,
            signals=[explicit_signal],
            workspace_root=tmp_path,
            memory_store=store,
        )
        assert explicit_report["ok"] is True
        assert explicit_report["total_redactions"] > 0
        assert explicit_report["redacted_signals"] >= 1

        results = engine.recall("auth boom", kind="terminal", since_hours=1.0)
        results_cfg = engine.recall("ConfigError", kind="terminal", since_hours=1.0)
        combined_returned = "\n".join(
            f"{r.get('window_title', '')}\n{r.get('url', '')}\n{r.get('content', '')}\n{r.get('snippet', '')}"
            for r in (results + results_cfg)
        )
        combined_recall_db = _dump_recall_rows(rec_db)
        combined_mem_db = _dump_memory_rows(mem_db)

        for secret in all_secrets:
            assert secret not in combined_returned, f"Leaked secret in recall result: {secret}"
            assert secret not in combined_recall_db, f"Leaked secret in recall_snapshots DB: {secret}"
            assert secret not in combined_mem_db, f"Leaked secret in memories DB: {secret}"

        assert results
        assert results[0]["dev_log_tailer"]["ok"] is True
        assert results[0]["dev_log_tailer"] == engine._last_dev_log_ingest_report
        assert "[REDACTED:" in combined_returned
        assert "[REDACTED:" in combined_mem_db
    finally:
        engine.close()
        store.close()


def test_blocked_secret_files_are_dropped(tmp_path: Path) -> None:
    bad_files: list[Path] = []
    for name in (".env", ".env.local", "credentials.json", "server.key"):
        p = tmp_path / name
        p.write_text(
            "Traceback (most recent call last):\n"
            '  File "x.py", line 1, in f\n'
            "ValueError: SECRET_KEY=never_ingest_me\n",
            encoding="utf-8",
        )
        bad_files.append(p)

    engine = TemporalRecallEngine(tmp_path / "recall.db", workspace_root=tmp_path)
    try:
        report = ingest_redacted_tailer_signals(engine, log_paths=bad_files)
        assert report["skipped_secret_files"] == 4
        assert report["ingested_count"] == 0
        assert engine.get_timeline(kind="terminal", since_hours=1.0, limit=10) == []

        cleaned, cats = redact_tailer_signal({"log_path": str(tmp_path / ".env"), "message": "oops"})
        assert cleaned is None
        assert cats == {}
    finally:
        engine.close()


def test_incremental_tailing_ingests_only_new_traceback(tmp_path: Path) -> None:
    log_file = tmp_path / "app.log"
    log_file.write_text(
        "Traceback (most recent call last):\n"
        '  File "worker.py", line 10, in run\n'
        "KeyError: first_missing_key\n",
        encoding="utf-8",
    )

    store = MemoryStore(tmp_path / "memory.db")
    store.initialize()
    engine = TemporalRecallEngine(tmp_path / "recall.db", workspace_root=tmp_path, memory_store=store)
    try:
        first_hits = engine.recall("first_missing_key", kind="terminal", since_hours=1.0)
        assert len(first_hits) == 1
        assert engine._last_dev_log_ingest_report["ingested_count"] == 1

        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(
                "\nTraceback (most recent call last):\n"
                '  File "worker.py", line 25, in run\n'
                "ValueError: second_bad_value\n"
            )

        second_hits = engine.recall("second_bad_value", kind="terminal", since_hours=1.0)
        assert len(second_hits) == 1
        assert engine._last_dev_log_ingest_report["ingested_count"] == 1

        timeline = engine.get_timeline(kind="terminal", since_hours=1.0, limit=10)
        assert len(timeline) == 2
    finally:
        engine.close()
        store.close()


def test_sanitize_consolidation_record_strips_secrets() -> None:
    raw = {
        "content": "failed with Authorization: Bearer super_secret_bearer_999 and password=my_pw_123",
        "snippet": "OPENAI_API_KEY=sk-proj-1234567890abcdefghijklmnop",
        "window_title": "AuthError Basic dXNlcjpwYXNzMTIzNDU=",
        "url": "https://user:urlpass@example.com/api",
        "summary": "token=abc123def456ghi",
        "message": "ok",
    }
    cleaned, cats = sanitize_consolidation_record(raw)
    assert cats
    for leaked in (
        "super_secret_bearer_999",
        "my_pw_123",
        "sk-proj-1234567890abcdefghijklmnop",
        "dXNlcjpwYXNzMTIzNDU=",
        "urlpass",
        "abc123def456ghi",
    ):
        assert leaked not in " ".join(str(v) for v in cleaned.values())
    assert cleaned["message"] == "ok"

    res = redact_devlog_secret_text("clean log line with no secrets")
    assert res.redacted is False
    assert res.total_redactions == 0
