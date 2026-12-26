from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from core.bus import Event, EventBus
from core.foresight import ForesightEngine
from core.synapses.venv_foresight_prune_synapse import (
    VenvForesightPruneSynapse,
    prune_candidates_by_venv,
)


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
    )
    (dist_dir / "METADATA").write_text(meta, encoding="utf-8")
    if top_level is not None:
        (dist_dir / "top_level.txt").write_text("\n".join(top_level) + "\n", encoding="utf-8")
    return dist_dir


def _build_mock_venv(root: Path) -> Path:
    sp = root / ".venv" / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    return sp


def _cand(slug: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "slug": slug,
        "title": f"Upgrade {slug}",
        "priority": 7,
        "gap_score": 0.72,
        "problem_statement": "Improves reliability of subsystem.",
        "proposed_architecture": "Adds bounded helper in core/sample.py.",
        "files_in_scope": ["core/sample.py", "tests/test_sample.py"],
        "acceptance_criteria": ["pytest passes"],
        "touches_overlay": False,
        "source_signals": ["scorecard"],
    }
    base.update(overrides)
    return base


def test_prunes_unreachable_and_keeps_reachable_candidates(tmp_path: Path) -> None:
    sp = _build_mock_venv(tmp_path)
    _create_dist_info(sp, "httpx", "0.27.0", "Async HTTP client", top_level=["httpx"])
    _create_dist_info(sp, "pydantic", "2.9.0", "Data validation", top_level=["pydantic"])

    candidates = [
        _cand("use-httpx-structured", required_packages=["httpx"]),
        _cand("use-pydantic-import", proposed_architecture="import pydantic\nValidate payloads."),
        _cand("stdlib-and-local", proposed_architecture="from sqlite3 import connect\nfrom core.foresight import ForesightEngine"),
        _cand("missing-chromadb", required_packages=["chromadb"]),
        _cand("missing-boto3-dotted", proposed_architecture="Call boto3.client to upload artifacts."),
        _cand("missing-pinecone-install", proposed_architecture="Run pip install pinecone before indexing."),
    ]

    kept, report = prune_candidates_by_venv(candidates, venv_path=tmp_path)
    kept_slugs = {c["slug"] for c in kept}

    assert kept_slugs == {"use-httpx-structured", "use-pydantic-import", "stdlib-and-local"}
    assert report["status"] == "pruned"
    assert report["installed_count"] == 2
    assert report["pruned_count"] == 3
    assert set(report["pruned_slugs"]) == {"missing-chromadb", "missing-boto3-dotted", "missing-pinecone-install"}

    by_slug = {c["slug"]: c for c in kept}
    assert by_slug["use-httpx-structured"]["venv_check"]["status"] == "reachable"
    assert by_slug["use-httpx-structured"]["venv_check"]["matched_packages"][0]["version"] == "0.27.0"
    assert by_slug["stdlib-and-local"]["venv_check"]["status"] == "no_external_deps"


def test_alias_resolution_and_top_level_matching(tmp_path: Path) -> None:
    sp = _build_mock_venv(tmp_path)
    _create_dist_info(sp, "PyYAML", "6.0.2", "YAML parser", top_level=["yaml"])
    _create_dist_info(sp, "Pillow", "10.4.0", "Imaging library", top_level=["PIL"])

    candidates = [
        _cand("yaml-loader", proposed_architecture="import yaml\nLoad config."),
        _cand("pillow-resize", proposed_architecture="from PIL import Image"),
        _cand("opencv-vision", proposed_architecture="import cv2\nAnalyze frames."),
    ]

    synapse = VenvForesightPruneSynapse()
    kept, report = synapse.prune_candidates_by_venv(candidates, venv_path=tmp_path)

    assert [c["slug"] for c in kept] == ["yaml-loader", "pillow-resize"]
    assert report["pruned_slugs"] == ["opencv-vision"]
    assert synapse.total_pruned == 1
    assert synapse.total_candidates_checked == 3


def test_secret_redaction_in_candidate_metadata_and_report(tmp_path: Path) -> None:
    sp = _build_mock_venv(tmp_path)
    fake_sk = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    fake_ghp = "ghp_1234567890abcdef1234567890abcdef1234"
    fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    fake_url_pass = "supersecretpw99"

    _create_dist_info(
        sp,
        "httpx",
        "0.27.0",
        f"Client using {fake_sk} and Bearer {fake_jwt} and https://admin:{fake_url_pass}@example.com API_KEY={fake_ghp}",
        top_level=["httpx"],
    )

    candidates = [
        _cand("httpx-clean", required_packages=["httpx"]),
        _cand(
            f"missing-{fake_sk}",
            required_packages=[f"chromadb"],
            proposed_architecture=f"Uses {fake_ghp} and Bearer {fake_jwt}",
        ),
    ]

    kept, report = prune_candidates_by_venv(candidates, venv_path=tmp_path)
    blob = json.dumps({"kept": kept, "report": report})

    for secret in (fake_sk, fake_ghp, fake_jwt, fake_url_pass):
        assert secret not in blob


def test_fail_open_when_venv_missing(tmp_path: Path) -> None:
    missing_root = tmp_path / "no_venv_here"
    candidates = [_cand("missing-chromadb", required_packages=["chromadb"])]

    kept, report = prune_candidates_by_venv(candidates, venv_path=missing_root)

    assert len(kept) == 1
    assert report["status"] == "skipped_no_venv"
    assert report["pruned_count"] == 0


def test_foresight_engine_get_upgrade_candidates_wiring_and_bus_event(tmp_path: Path) -> None:
    sp = _build_mock_venv(tmp_path)
    _create_dist_info(sp, "httpx", "0.27.0", "HTTP client", top_level=["httpx"])

    bus = EventBus()
    received: list[Event] = []

    async def _on_event(event: Event) -> None:
        received.append(event)

    bus.subscribe("foresight.venv.pruned", _on_event)
    bus.subscribe("foresight.horizon.scanned", _on_event)

    engine = ForesightEngine(":memory:", bus=bus)
    try:
        extras = [
            _cand(
                "celestia-httpx-client",
                priority=9,
                gap_score=0.92,
                files_in_scope=["core/httpx_helper.py", "tests/test_httpx_helper.py"],
                proposed_architecture="import httpx\nUse httpx async client for checks.",
            ),
            _cand(
                "celestia-chromadb-store",
                priority=9,
                gap_score=0.95,
                files_in_scope=["core/chroma_helper.py", "tests/test_chroma_helper.py"],
                proposed_architecture="import chromadb\nPersist vectors in chromadb.",
            ),
            _cand(
                "celestia-stdlib-helper",
                priority=9,
                gap_score=0.90,
                files_in_scope=["core/stdlib_helper.py", "tests/test_stdlib_helper.py"],
                proposed_architecture="import json\nUse stdlib.",
            ),
        ]

        async def _run() -> list[dict[str, Any]]:
            result = engine.get_upgrade_candidates(
                {"capability_scorecard": {}},
                extra_candidates=extras,
                venv_path=tmp_path,
                enable_council_review=False,
                limit=10,
                bus=bus,
            )
            await asyncio.sleep(0.05)
            return result

        out = asyncio.run(_run())
        slugs = {c["slug"] for c in out}

        assert "celestia-chromadb-store" not in slugs
        assert "celestia-httpx-client" in slugs
        assert "celestia-stdlib-helper" in slugs

        prune_report = engine._last_venv_prune
        assert prune_report is not None
        assert "celestia-chromadb-store" in prune_report["pruned_slugs"]

        topics = {e.topic for e in received}
        assert "foresight.venv.pruned" in topics
        assert "foresight.horizon.scanned" in topics
    finally:
        engine.close()
