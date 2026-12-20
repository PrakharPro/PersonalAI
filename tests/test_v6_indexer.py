from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from core.bus import Event, EventBus
from core.indexer import KnowledgeIndexer, chunk_markdown, chunk_python_source, chunk_regex_code
from core.memory import HashingEmbedder
from core.tools.rag_tools import register_rag_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


def test_python_ast_and_regex_code_and_markdown_chunking() -> None:
    py_src = (
        "import math\n\n"
        "def compute_rrf(rank_a: int, rank_b: int) -> float:\n"
        "    return 1.0 / (60 + rank_a) + 1.0 / (60 + rank_b)\n\n"
        "class VectorIndex:\n"
        "    def search_knn(self, query: str) -> list[int]:\n"
        "        return [1, 2, 3]\n"
    )
    py_chunks = chunk_python_source(py_src, file_label="engine.py")
    syms = {c.symbol: c for c in py_chunks}
    assert "compute_rrf" in syms
    assert syms["compute_rrf"].kind == "function"
    assert syms["compute_rrf"].start_line == 3
    assert syms["compute_rrf"].end_line == 4
    assert "VectorIndex" in syms
    assert syms["VectorIndex"].start_line == 6

    ts_src = (
        "export async function fetchWorkspaceFiles(root: string) {\n"
        "  return root;\n"
        "}\n\n"
        "export class CanvasPreview {\n"
        "  render() { return '<div/>'; }\n"
        "}\n"
    )
    ts_chunks = chunk_regex_code(ts_src, file_label="canvas.ts")
    ts_syms = {c.symbol for c in ts_chunks}
    assert "fetchWorkspaceFiles" in ts_syms
    assert "CanvasPreview" in ts_syms

    md_src = (
        "# Architecture Overview\n"
        "High-level notes on Kiri v6.\n\n"
        "## Hybrid Retrieval\n"
        "Combines Porter FTS5 BM25 with cosine similarity via RRF.\n\n"
        "### Indexer Exclusions\n"
        "Skips node_modules and .git directories automatically.\n"
    )
    md_chunks = chunk_markdown(md_src, file_label="DESIGN.md")
    md_syms = [c.symbol for c in md_chunks]
    assert md_syms == ["Architecture Overview", "Hybrid Retrieval", "Indexer Exclusions"]
    assert md_chunks[1].start_line == 4


async def test_incremental_indexing_skip_edit_delete_skip_dirs_and_progress(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / ".git").mkdir()
    (ws / ".git" / "config.py").write_text("def should_never_be_indexed(): pass\n", encoding="utf-8")
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "pkg.js").write_text("function ignoredPkg() {}\n", encoding="utf-8")
    (ws / "binary.txt").write_bytes(b"\x00\x01\x02binary_blob")

    f_py = ws / "auth_service.py"
    f_py.write_text(
        "def verify_jwt_signature(token: str) -> bool:\n"
        "    return token.startswith('eyJ')\n",
        encoding="utf-8",
    )
    f_md = ws / "README.md"
    f_md.write_text("# Auth Service\nHandles OAuth2 token rotation and PKCE.\n", encoding="utf-8")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    progress_events: list[Event] = []
    bus.subscribe("indexer.progress", lambda ev: progress_events.append(ev))

    idx = KnowledgeIndexer(tmp_path / "idx.db", embedder=HashingEmbedder(dim=128))
    try:
        # 1. Initial index
        st1 = await idx.index_root_async(ws, kind="workspace", bus=bus)
        await bus.drain()
        assert st1["files_indexed"] == 2  # binary.txt skipped, .git & node_modules skipped
        assert st1["files_skipped"] == 1  # binary.txt skipped as binary/empty
        assert st1["chunks_indexed"] >= 2
        assert any(e.payload.get("status") == "completed" for e in progress_events)

        # 2. Second run with unchanged mtime_ns/size_bytes skips cleanly
        st2 = idx.index_root(ws, kind="workspace")
        assert st2["files_indexed"] == 0
        assert st2["files_skipped"] == 3  # 2 unchanged + 1 binary.txt

        # 3. Modify f_py -> re-indexes only modified file and replaces stale chunks
        f_py.write_text(
            "def verify_jwt_signature(token: str) -> bool:\n"
            "    return token.startswith('eyJ')\n\n"
            "def rotate_refresh_cookie(uid: int) -> str:\n"
            "    return f'cookie-{uid}'\n",
            encoding="utf-8",
        )
        # Ensure mtime_ns visibly advances on fast Windows filesystems
        cur_ns = f_py.stat().st_mtime_ns + 1_000_000_000
        os.utime(f_py, ns=(cur_ns, cur_ns))

        st3 = idx.index_root(ws, kind="workspace")
        assert st3["files_indexed"] == 1
        assert st3["files_skipped"] == 2  # 1 unchanged + 1 binary.txt
        hits_new = idx.search("rotate_refresh_cookie", scope="workspace", workspace_path=ws)
        assert hits_new and hits_new[0]["symbol"] == "rotate_refresh_cookie"

        # 4. Delete f_md -> stale chunks removed automatically
        f_md.unlink()
        st4 = idx.index_root(ws, kind="workspace")
        assert st4["files_removed"] == 1
        assert not idx.search("PKCE", scope="workspace", workspace_path=ws)
        assert not idx.search("should_never_be_indexed")
    finally:
        idx.close()
        await bus.shutdown()


async def test_pinned_folders_hybrid_rrf_and_rag_tools(tmp_path: Path) -> None:
    ws = tmp_path / "my_app"
    ws.mkdir()
    (ws / "payments.py").write_text(
        "def reconcile_stripe_webhook(event_id: str) -> dict:\n"
        "    '''Verify webhook signature and mark invoice paid.'''\n"
        "    return {'id': event_id, 'paid': True}\n",
        encoding="utf-8",
    )

    docs = tmp_path / "architecture_notes"
    docs.mkdir()
    (docs / "runbook.md").write_text(
        "# Incident Runbook\n"
        "## Database Failover\n"
        "Run pg_promote on replica-2 when WAL replication lag exceeds 30 seconds.\n",
        encoding="utf-8",
    )

    idx = KnowledgeIndexer(tmp_path / "rag.db", embedder=HashingEmbedder(dim=128))
    reg = ToolRegistry()
    register_rag_tools(reg, idx)

    try:
        assert reg.get("knowledge_search") is not None
        assert reg.get("knowledge_search").tier == ToolTier.READ_ONLY
        assert reg.get("knowledge_manage") is not None
        assert reg.get("knowledge_manage").tier == ToolTier.SAFE_WRITE

        ctx = ToolContext(active_workspace_path=str(ws))

        # Index workspace via knowledge_manage
        r_idx = await reg.execute("knowledge_manage", {"action": "index_workspace"}, ctx)
        assert r_idx.ok is True
        assert json.loads(r_idx.output)["files_indexed"] == 1

        # Pin docs folder via knowledge_manage
        r_add = await reg.execute(
            "knowledge_manage",
            {"action": "add_folder", "path": str(docs), "label": "Ops Runbooks"},
            ctx,
        )
        assert r_add.ok is True
        folder_id = json.loads(r_add.output)["folder"]["id"]

        # List folders & status
        r_list = await reg.execute("knowledge_manage", {"action": "list_folders"}, ctx)
        assert json.loads(r_list.output)["count"] == 2
        r_stat = await reg.execute("knowledge_manage", {"action": "status"}, ctx)
        assert json.loads(r_stat.output)["total_chunks"] >= 2

        # Search across workspace code
        r_code = await reg.execute(
            "knowledge_search",
            {"query": "reconcile_stripe_webhook invoice", "scope": "workspace", "top_k": 5},
            ctx,
        )
        assert r_code.ok is True
        code_data = json.loads(r_code.output)
        assert code_data["count"] >= 1
        assert code_data["results"][0]["symbol"] == "reconcile_stripe_webhook"
        assert code_data["results"][0]["start_line"] == 1

        # Search across pinned docs
        r_docs = await reg.execute(
            "knowledge_search",
            {"query": "pg_promote replication lag", "scope": "docs", "top_k": 5},
            ctx,
        )
        assert r_docs.ok is True
        docs_data = json.loads(r_docs.output)
        assert docs_data["count"] >= 1
        assert docs_data["results"][0]["symbol"] == "Database Failover"

        # Remove pinned folder clears its chunks too
        r_rem = await reg.execute("knowledge_manage", {"action": "remove_folder", "path": str(folder_id)}, ctx)
        assert r_rem.ok is True and json.loads(r_rem.output)["removed"] is True
        assert not idx.search("pg_promote", scope="docs")
    finally:
        idx.close()
