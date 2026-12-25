from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import core.brain as brain_mod
import core.indexer as indexer_mod
import core.router_intel as router_intel_mod
from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainConfig,
    BrainContext,
    HybridBrain,
    StreamTextFilter,
    _assemble_context_ref_blocks,
    _detect_degenerate_stream_loop,
    _hydrate_context_ref,
    _read_context_file_slice_cached,
    _strip_leaked_tool_markup,
    parse_brain_response,
)
from core.indexer import KnowledgeIndexer, _expand_code_tokens
from core.memory import HashingEmbedder
from core.personalities import PersonaSettings
from core.tools.registry import ToolContext, ToolRegistry


def _make_brain(monkeypatch: pytest.MonkeyPatch, handler: Any) -> HybridBrain:
    env_key = "TEST_BRAIN_RAG_PRECISION_KEY"
    monkeypatch.setenv(env_key, "sk-test-rag-precision-key")
    cfg = BrainConfig(
        primary_provider="deepseek",
        api_key_env=env_key,
        local_fallback_policy="never",
        deepseek_retry_429_attempts=0,
    )
    return HybridBrain(cfg, transport=httpx.MockTransport(handler))


def test_strip_leaked_tool_markup_blocks_tool_code_and_triple_tool_call() -> None:
    tc_leak = 'Before.\n<tool_code>\nprint(read_file("secret.env"))\n</tool_code>\nAfter.'
    cleaned_tc = _strip_leaked_tool_markup(tc_leak)
    assert "<tool_code>" not in cleaned_tc.lower()
    assert "secret.env" not in cleaned_tc
    assert cleaned_tc == "Before.\nAfter."

    # Unclosed <tool_code> tail
    tc_tail = "Answer ready.\n<tool_code>\nrun_shell('rm -rf /')"
    assert _strip_leaked_tool_markup(tc_tail) == "Answer ready."

    # <<<TOOL_CALL>> ... <<<END_TOOL_CALL>>
    triple_leak = (
        'Heading.\n<<<TOOL_CALL>>\n{"name": "fs_read", "args": {"path": "x.py"}}\n<<<END_TOOL_CALL>>\nTail.'
    )
    cleaned_triple = _strip_leaked_tool_markup(triple_leak)
    assert "TOOL_CALL" not in cleaned_triple
    assert "fs_read" not in cleaned_triple
    assert cleaned_triple == "Heading.\nTail."

    # <<<SYSTEM_TOOL_CALL>> ... <<<END_SYSTEM_TOOL_CALL>>
    sys_leak = (
        'Intro. <<<SYSTEM_TOOL_CALL>>{"tool":"shell_exec","cmd":"whoami"}<<<END_SYSTEM_TOOL_CALL>> Outro.'
    )
    assert _strip_leaked_tool_markup(sys_leak) == "Intro. Outro."

    # Stray closing tag and unclosed <<<SYSTEM_TOOL_CALL>> tail
    assert _strip_leaked_tool_markup("Keep this. <<</TOOL_CALL>>") == "Keep this."
    assert _strip_leaked_tool_markup("Safe prefix. <<<SYSTEM_TOOL_CALL>>unclosed payload") == "Safe prefix."

    # Leading <kiri-meta .../> MUST remain intact for parse_brain_response mood extraction
    parsed = parse_brain_response('<kiri-meta mood="copilot"/><tool_code>x()</tool_code>Clean reply.')
    assert parsed["mood"] == "copilot"
    assert parsed["bubble"] == "Clean reply."

    # Stray mid-body <kiri-meta/> stripped; meta-only body rejected
    parsed_mid = parse_brain_response('<kiri-meta mood="hype"/>Hello <kiri-meta mood="chill"/>world.')
    assert parsed_mid["mood"] == "hype"
    assert parsed_mid["bubble"] == "Hello world."
    with pytest.raises(ValueError):
        parse_brain_response('<kiri-meta mood="chill"/><kiri-meta mood="copilot"/>')


@pytest.mark.parametrize("chunk_size", [1, 5, 7])
def test_stream_text_filter_strips_arena_markup_across_boundaries_and_preserves_heredocs(
    chunk_size: int,
) -> None:
    payload = (
        "Start "
        '<tool_code>\nprint("leak")\n</tool_code>'
        " mid "
        '<<<SYSTEM_TOOL_CALL>>{"name":"shell_exec"}<<<END_SYSTEM_TOOL_CALL>>'
        '<<<TOOL_CALL>>{"name":"fs_read"}<<<END_TOOL_CALL>>'
        " end."
    )
    stf = StreamTextFilter()
    out = "".join(stf.feed(payload[i : i + chunk_size]) for i in range(0, len(payload), chunk_size))
    out += stf.flush()
    assert "tool_code" not in out.lower()
    assert "TOOL_CALL" not in out
    assert "print(" not in out
    assert "shell_exec" not in out
    assert "fs_read" not in out
    assert "Start" in out and "mid" in out and "end." in out

    # Preserve ordinary '<', '<<', bash heredoc '<<< "heredoc"', and git conflict markers '<<<<<<< HEAD'
    benign = 'If a < b and x << 2; cat <<< "heredoc"; <<<<<<< HEAD'
    stf_ok = StreamTextFilter()
    out_ok = "".join(stf_ok.feed(benign[i : i + chunk_size]) for i in range(0, len(benign), chunk_size))
    out_ok += stf_ok.flush()
    assert out_ok == benign


def test_detect_degenerate_stream_loop_catches_kiri_meta_repetition() -> None:
    three_tags = (
        '<kiri-meta mood="chill"/>\n'
        '<kiri-meta mood="copilot"/>\n'
        '<kiri-meta mood="hype"/>\n'
        "Normal reply."
    )
    is_loop_3, _ = _detect_degenerate_stream_loop(three_tags)
    assert is_loop_3 is False

    four_tags = (
        "Prefix text.\n"
        '<kiri-meta mood="chill"/>\n'
        '<kiri-meta mood="copilot"/>\n'
        '<kiri-meta mood="side_eye"/>\n'
        '<kiri-meta mood="grounded"/>\n'
    )
    is_loop_4, cleaned = _detect_degenerate_stream_loop(four_tags)
    assert is_loop_4 is True
    assert "kiri-meta" not in cleaned.lower()
    assert cleaned == "Prefix text."


@pytest.mark.asyncio
async def test_respond_with_tools_aborts_runaway_kiri_meta_sse_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spam = ['<kiri-meta mood="copilot"/>\n' for _ in range(12)]
    sse_lines = [f'data: {json.dumps({"choices": [{"delta": {"content": ch}}]})}\n\n' for ch in spam]
    sse_lines.append('data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n')
    sse_lines.append("data: [DONE]\n\n")

    def _sse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(sse_lines).encode("utf-8"),
        )

    brain = _make_brain(monkeypatch, _sse_handler)
    try:
        reg = ToolRegistry()
        deltas: list[str] = []
        resp = await brain.respond_with_tools(
            "status",
            context=BrainContext(surface="chat_window", stream_mode=True),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
            on_text_delta=deltas.append,
        )
        assert resp.finish_reason == "degenerate_loop"
        assert resp.error_kind == "degenerate_loop"
        assert resp.bubble == ""
        assert "kiri-meta" not in "".join(deltas).lower()
    finally:
        await brain.close()


def test_static_system_prompt_identity_and_non_default_prompt_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = hashlib.sha256(STATIC_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert len(digest) == 64

    calls = [0]
    real_compose = brain_mod.compose_dynamic_system_prompt

    def _spy_compose(**kwargs: Any) -> str:
        calls[0] += 1
        return real_compose(**kwargs)

    monkeypatch.setattr(brain_mod, "compose_dynamic_system_prompt", _spy_compose)
    brain = _make_brain(monkeypatch, lambda _req: httpx.Response(200, json={}))

    # Baseline default persona preserves exact STATIC_SYSTEM_PROMPT singleton identity and caches
    m_def1 = brain.build_messages("hi", context=BrainContext())
    m_def2 = brain.build_messages("again", context=BrainContext())
    assert m_def1[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m_def2[0]["content"] is STATIC_SYSTEM_PROMPT
    assert calls[0] == 1

    # Non-default persona caches by (profile_id, outfit, persona_sig, capability_manifest)
    ps = PersonaSettings(assistant_name="Kiri", persona_intensity="full", outfit_roleplay_strength="full")
    ctx_a = BrainContext(personality="warm", active_outfit="maid", persona_settings=ps)
    m_a1 = brain.build_messages("turn 1", context=ctx_a)
    m_a2 = brain.build_messages("turn 2", context=ctx_a)
    assert m_a1[0]["content"] == m_a2[0]["content"]
    assert m_a1[0]["content"] is m_a2[0]["content"]
    assert calls[0] == 2

    # Outfit change invalidates key
    ctx_b = BrainContext(personality="warm", active_outfit="school", persona_settings=ps)
    m_b = brain.build_messages("turn 3", context=ctx_b)
    assert m_b[0]["content"] != m_a1[0]["content"]
    assert calls[0] == 3

    # Manifest change clears cache
    brain.set_static_capability_manifest("Extra tools enabled.")
    m_a3 = brain.build_messages("turn 4", context=ctx_a)
    assert "Extra tools enabled." in m_a3[0]["content"]
    assert calls[0] == 4


def test_context_ref_mtime_cache_bullet_cleanliness_and_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _read_context_file_slice_cached.cache_clear()
    sample = tmp_path / "sample.py"
    sample.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")

    read_calls = [0]
    real_read_text = Path.read_text

    def _spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.resolve() == sample.resolve():
            read_calls[0] += 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy_read_text)

    h1 = _hydrate_context_ref(f"@{sample}:1-2")
    h2 = _hydrate_context_ref(f"@{sample}:1-2")
    assert h1 == h2
    assert "alpha = 1" in h1 and "gamma = 3" not in h1
    assert read_calls[0] == 1

    # Modify file content & advance mtime_ns -> cache misses and re-reads
    sample.write_text("alpha = 99\nbeta = 2\ngamma = 3\n", encoding="utf-8")
    new_ns = sample.stat().st_mtime_ns + 1_000_000_000
    os.utime(sample, ns=(new_ns, new_ns))
    h3 = _hydrate_context_ref(f"@{sample}:1-2")
    assert "alpha = 99" in h3
    assert read_calls[0] == 2

    # Pre-formatted [...] blocks must NOT get a redundant '- ' bullet prefix
    bracket_block = "[RAG @codebase matches]\n- core/brain.py:1-10 (HybridBrain)\nclass HybridBrain: pass"
    assert _hydrate_context_ref(bracket_block) == bracket_block
    assert not _hydrate_context_ref(bracket_block).startswith("- ")

    # Deduplication & bounded char budget preserve internal directives
    big_a = "[LARGE BLOCK A]\n" + ("A" * 900)
    big_b = "[LARGE BLOCK B]\n" + ("B" * 900)
    directive = "[VAGUS NEUROMODULATION (night_guardian)]\nStay precise."
    champ = "[ACTIVE CHAMPION DIRECTIVE (coding)]\nVerify tests."
    assembled = _assemble_context_ref_blocks(
        [big_a, big_a, big_b, directive, champ],
        max_total_chars=1200,
    )
    assert directive in assembled
    assert champ in assembled
    assert sum(1 for item in assembled if item == big_a) == 1
    non_dir_chars = sum(len(item) for item in assembled if item not in (directive, champ))
    assert non_dir_chars <= 1200 - len(directive) - len(champ)


@pytest.mark.asyncio
async def test_respond_with_tools_async_concurrent_rag_dedup_and_single_classify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main_thread = threading.current_thread()
    thread_ids: list[int] = []
    barrier = threading.Barrier(2, timeout=2.0)
    seen_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Answered."}}]},
        )

    explicit_file = tmp_path / "covered.py"
    explicit_file.write_text("def covered_fn():\n    return 1\n", encoding="utf-8")
    shared_file = tmp_path / "shared.py"
    shared_file.write_text("def shared_fn():\n    return 2\n", encoding="utf-8")
    doc_file = tmp_path / "guide.md"
    doc_file.write_text("# Guide\nDetails here.\n", encoding="utf-8")

    class _ConcurrentFakeIndexer:
        def search(
            self,
            query: str,
            *,
            scope: str = "all",
            workspace_path: str | None = None,
            top_k: int = 5,
        ) -> list[dict[str, Any]]:
            del query, workspace_path, top_k
            assert threading.current_thread() is not main_thread
            thread_ids.append(threading.get_ident())
            # Prove @codebase and @docs execute concurrently via asyncio.gather
            barrier.wait()
            if scope == "workspace":
                return [
                    {
                        "file_path": str(explicit_file),
                        "symbol": "covered_fn",
                        "start_line": 1,
                        "end_line": 2,
                        "content": "def covered_fn():\n    return 1",
                    },
                    {
                        "file_path": str(shared_file),
                        "symbol": "shared_fn",
                        "start_line": 1,
                        "end_line": 10,
                        "content": "def shared_fn():\n    return 2",
                    },
                ]
            return [
                # Overlapping chunk in shared_file -> must be deduplicated across scopes
                {
                    "file_path": str(shared_file),
                    "symbol": "shared_fn",
                    "start_line": 2,
                    "end_line": 9,
                    "content": "def shared_fn():\n    return 2",
                },
                {
                    "file_path": str(doc_file),
                    "symbol": "Guide",
                    "start_line": 1,
                    "end_line": 2,
                    "content": "# Guide\nDetails here.",
                },
            ]

    classify_calls = [0]
    real_classify = router_intel_mod.classify_task_kind

    def _spy_classify(text: str) -> str:
        classify_calls[0] += 1
        return real_classify(text)

    monkeypatch.setattr(router_intel_mod, "classify_task_kind", _spy_classify)

    telemetry_kinds: list[str] = []

    class _FakeTelemetry:
        def record_turn(self, provider: str, model: str, *, task_kind: str = "", **_kw: Any) -> None:
            del provider, model
            telemetry_kinds.append(task_kind)

    class _FakeEvolver:
        def get_champion(self, task_kind: str) -> dict[str, Any]:
            return {"id": 7, "prompt_text": f"Champion rule for {task_kind}."}

    class _FakeUserTwin:
        async def observe_user_turn(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"evaluated": False}

        def get_turn_directive(self, task_kind: str) -> str:
            return f"[USER TWIN TASTE & INVARIANTS]\nRule for {task_kind}."

        def record_assistant_turn(self, *_a: Any, **_kw: Any) -> None:
            pass

    brain = _make_brain(monkeypatch, _handler)
    reg = ToolRegistry()
    state = SimpleNamespace(
        indexer=_ConcurrentFakeIndexer(),
        telemetry_engine=_FakeTelemetry(),
        prompt_evolver=_FakeEvolver(),
        user_twin=_FakeUserTwin(),
    )
    tctx = ToolContext(brain=brain, registry=reg, state=state)
    try:
        resp = await brain.respond_with_tools(
            "Debug why shared_fn fails pytest",
            context=BrainContext(
                surface="chat_window",
                workspace_path=str(tmp_path),
                context_refs=(f"@{explicit_file}:1-2", "@codebase", "@codebase", "@docs"),
            ),
            registry=reg,
            tool_ctx=tctx,
        )
        assert resp.bubble == "Answered."
        assert len(thread_ids) == 2
        assert classify_calls[0] == 1
        assert telemetry_kinds == ["debugging"]

        user_msg = seen_payloads[-1]["messages"][-1]["content"]
        # No redundant '- [' bullet prefix on RAG or directive blocks
        assert "\n- [RAG " not in user_msg
        assert "\n- [ACTIVE CHAMPION DIRECTIVE" not in user_msg
        assert "\n- [USER TWIN " not in user_msg
        # covered_fn excluded from RAG block because explicit @file covers lines 1-2
        assert user_msg.count("covered_fn") == 1
        # shared_fn included only once across @codebase + @docs
        assert user_msg.count("def shared_fn():") == 1
        # Duplicate @codebase ref emitted only once
        assert user_msg.count("[RAG @codebase matches]") == 1
        assert "[RAG @docs matches]" in user_msg
    finally:
        await brain.close()


def test_indexer_code_token_expansion_and_weighted_ranking(tmp_path: Path) -> None:
    assert {"hybridbrain", "hybrid", "brain"}.issubset(set(_expand_code_tokens("HybridBrain")))
    xml_toks = set(_expand_code_tokens("XMLHttpRequest"))
    assert {"xmlhttprequest", "xml", "http", "request"}.issubset(xml_toks)
    assert {"run_ghost_shift", "run", "ghost", "shift"}.issubset(set(_expand_code_tokens("run_ghost_shift")))
    path_toks = set(_expand_code_tokens("core/tools/rag_tools.py"))
    assert {"core", "tools", "rag_tools.py", "rag_tools", "rag"}.issubset(path_toks)

    ws = tmp_path / "repo"
    (ws / "core" / "tools").mkdir(parents=True)
    (ws / "core" / "brain_mod.py").write_text(
        "class HybridBrain:\n    def route(self):\n        return 'ok'\n",
        encoding="utf-8",
    )
    (ws / "core" / "steward_mod.py").write_text(
        "def run_ghost_shift(repo_path: str) -> dict:\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (ws / "core" / "noise.py").write_text(
        "def pruning_helper(items: list) -> list:\n"
        "    # Mentions HybridBrain run_ghost_shift rag_tools in a comment many times:\n"
        "    # hybrid brain ghost shift rag tools HybridBrain run_ghost_shift\n"
        "    return items\n",
        encoding="utf-8",
    )
    (ws / "core" / "tools" / "rag_tools.py").write_text(
        "def register_tools(reg):\n    return reg\n",
        encoding="utf-8",
    )

    idx = KnowledgeIndexer(tmp_path / "idx.db", embedder=HashingEmbedder(dim=128))
    try:
        idx.index_root(ws, kind="workspace")

        # Natural-language split query matches camelCase symbol #1
        hits_hb = idx.search("hybrid brain", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_hb and hits_hb[0]["symbol"] == "HybridBrain"

        # Exact camelCase symbol beats noisy content mentions
        hits_exact = idx.search("HybridBrain", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_exact and hits_exact[0]["symbol"] == "HybridBrain"

        # Natural-language split query matches snake_case symbol #1
        hits_gs = idx.search("ghost shift", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_gs and hits_gs[0]["symbol"] == "run_ghost_shift"

        # Filename/path match ranks rag_tools.py #1 over noise.py comment mentions
        hits_path = idx.search("rag_tools", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_path and Path(hits_path[0]["file_path"]).name == "rag_tools.py"

        # Partial substring 'run' inside 'pruning_helper' must NOT get exact symbol boost over run_ghost_shift
        hits_run = idx.search("run_ghost_shift", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_run and hits_run[0]["symbol"] == "run_ghost_shift"
        assert hits_run[0]["score"] > hits_run[-1]["score"]
    finally:
        idx.close()


def test_indexer_diversity_cap_overlap_dedup_vector_cache_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "div_repo"
    ws.mkdir()

    # File A has 6 matching functions; File B and File C each have 1
    many_funcs = "\n\n".join(
        f"def token_bucket_handler_{i}(req):\n    return token_bucket_handler_{i}" for i in range(6)
    )
    (ws / "many_handlers.py").write_text(many_funcs + "\n", encoding="utf-8")
    (ws / "secondary.py").write_text(
        "def token_bucket_limiter(rate: int) -> int:\n    return rate\n",
        encoding="utf-8",
    )
    (ws / "tertiary.py").write_text(
        "def token_bucket_metrics(name: str) -> str:\n    return name\n",
        encoding="utf-8",
    )

    idx = KnowledgeIndexer(tmp_path / "div.db", embedder=HashingEmbedder(dim=128))
    try:
        idx.index_root(ws, kind="workspace")

        # Default max_per_file=3 caps many_handlers.py so other files surface
        hits_def = idx.search("token_bucket", scope="workspace", workspace_path=ws, top_k=6)
        many_count = sum(1 for h in hits_def if Path(h["file_path"]).name == "many_handlers.py")
        assert many_count <= 3
        names_def = {Path(h["file_path"]).name for h in hits_def}
        assert {"many_handlers.py", "secondary.py", "tertiary.py"}.issubset(names_def)

        # Explicit max_per_file=2 caps even tighter
        hits_2 = idx.search("token_bucket", scope="workspace", workspace_path=ws, top_k=6, max_per_file=2)
        assert sum(1 for h in hits_2 if Path(h["file_path"]).name == "many_handlers.py") <= 2

        # Overlapping line-range dedup within the same file
        with idx._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO knowledge_chunks (
                    file_path, root_path, scope, kind, symbol, start_line, end_line, content, embedding
                ) VALUES (?, ?, 'workspace', 'function', 'token_bucket_limiter_dup', 1, 2, ?, ?)
                """,
                (
                    str((ws / "secondary.py").resolve()),
                    str(ws.resolve()),
                    "def token_bucket_limiter(rate: int) -> int:\n    return rate",
                    indexer_mod._pack_vec(idx.embedder.embed("token_bucket_limiter")),
                ),
            )
        idx._invalidate_vector_cache()
        hits_ov = idx.search("token_bucket_limiter", scope="workspace", workspace_path=ws, top_k=6, max_per_file=5)
        sec_hits = [h for h in hits_ov if Path(h["file_path"]).name == "secondary.py"]
        assert len(sec_hits) == 1

        # Vector cache reuses built matrix without re-querying DB
        build_calls = [0]
        orig_get_entry = idx._get_vector_cache_entry

        def _spy_get_entry(*args: Any, **kwargs: Any) -> Any:
            cache_key = kwargs.get("cache_key")
            existed = cache_key in idx._vec_cache
            res = orig_get_entry(*args, **kwargs)
            if not existed:
                build_calls[0] += 1
            return res

        monkeypatch.setattr(idx, "_get_vector_cache_entry", _spy_get_entry)
        idx._vec_cache.clear()
        v_before = idx._vec_cache_version
        idx.search("token_bucket", scope="workspace", workspace_path=ws, top_k=5)
        idx.search("token_bucket_metrics", scope="workspace", workspace_path=ws, top_k=5)
        assert build_calls[0] == 1

        # No-op index_root MUST NOT invalidate cache
        st_noop = idx.index_root(ws, kind="workspace")
        assert st_noop["files_indexed"] == 0
        assert idx._vec_cache_version == v_before

        # Stdlib fallback (no numpy) produces consistent results
        monkeypatch.setattr(indexer_mod, "_np", None)
        hits_fallback = idx.search("token_bucket_limiter", scope="workspace", workspace_path=ws, top_k=5)
        assert hits_fallback and hits_fallback[0]["symbol"] == "token_bucket_limiter"
    finally:
        idx.close()


def test_indexer_index_file_incremental_skip_edit_delete_and_cache_invalidation(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    note = docs / "runbook.md"
    note.write_text("# Failover Guide\nPromote quorum_alpha_token when lag rises.\n", encoding="utf-8")

    idx = KnowledgeIndexer(tmp_path / "single.db", embedder=HashingEmbedder(dim=128))
    try:
        r1 = idx.index_file(note, kind="docs")
        assert r1["indexed"] is True
        assert r1["status"] == "indexed"
        assert r1["chunks_indexed"] >= 1
        assert idx.search("quorum_alpha_token", scope="docs")

        v_after_first = idx._vec_cache_version
        # Warm cache
        assert idx.search("quorum_alpha_token", scope="docs")

        # Unchanged mtime/size skips cleanly and preserves cache version
        r2 = idx.index_file(note, kind="docs")
        assert r2["skipped"] is True
        assert r2["indexed"] is False
        assert r2["status"] == "skipped"
        assert idx._vec_cache_version == v_after_first

        # Edit + bump mtime_ns -> re-indexes & invalidates vector cache
        note.write_text("# Failover Guide\nPromote replica_omega_signal immediately.\n", encoding="utf-8")
        new_ns = note.stat().st_mtime_ns + 1_000_000_000
        os.utime(note, ns=(new_ns, new_ns))

        r3 = idx.index_file(note, kind="docs")
        assert r3["indexed"] is True
        assert r3["status"] == "indexed"
        assert idx._vec_cache_version > v_after_first
        assert not idx.search("quorum_alpha_token", scope="docs")
        assert idx.search("replica_omega_signal", scope="docs")

        # Delete file -> index_file cleans up stale chunks & invalidates cache
        v_before_del = idx._vec_cache_version
        note.unlink()
        r4 = idx.index_file(note, kind="docs")
        assert r4["removed"] is True
        assert r4["status"] == "removed"
        assert idx._vec_cache_version > v_before_del
        assert not idx.search("replica_omega_signal", scope="docs")

        # remove_folder invalidates cache too
        other = docs / "extra.md"
        other.write_text("# Extra\nUnique zebra_token.\n", encoding="utf-8")
        idx.index_file(other, kind="docs", root_path=docs)
        v_before_rem = idx._vec_cache_version
        assert idx.remove_folder(docs) is True
        assert idx._vec_cache_version > v_before_rem
        assert not idx.search("zebra_token", scope="docs")
    finally:
        idx.close()
