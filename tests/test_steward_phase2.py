from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from core.affect import CompanionMood, KiriAffectEngine
from core.brain import BrainContext, HybridBrain
from core.prompt_evolver import PromptEvolverEngine
from core.snapshots import CheckpointManager
from core.steward import STEWARD_DEEP_MODEL, STEWARD_LIGHTNING_MODEL, StewardEngine, discover_targeted_tests
from core.token_optimizer import TokenOptimizer
from core.tools.registry import ToolContext, ToolRegistry, ToolSpec, ToolTier
from core.user_twin import UserTwinEngine, is_sycophantic_or_unsafe_rule, register_user_twin_tools
from core.vision import CapturedImage
from core.web_server import WorkbenchContext, build_workbench_app


def _init_repo_with_test(repo_dir: Path) -> None:
    (repo_dir / "pkg").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=str(repo_dir), check=True, capture_output=True)


@pytest.mark.asyncio
async def test_shadow_patch_furnace_ast_discovery_pytest_tournament_and_atomic_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key1 = "nvapi-CrownKeyPhase2Furnace1111111"
    key2 = "nvapi-StewardKeyPhase2Furnace22222"
    monkeypatch.setenv("NVIDIA_API_KEY", key1)
    monkeypatch.setenv("NVIDIA_API_KEY_2", key2)

    repo = tmp_path / "furnace_repo"
    _init_repo_with_test(repo)

    # Introduce a bug in pkg/calc.py (uncommitted dirty state)
    buggy_src = "def add(a: int, b: int) -> int:\n    return a - b\n"
    (repo / "pkg" / "calc.py").write_text(buggy_src, encoding="utf-8")

    # Verify AST reverse-import test discovery finds tests/test_calc.py
    discovered = discover_targeted_tests(repo, ["pkg/calc.py"])
    assert discovered == ["tests/test_calc.py"]

    auth_headers: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        auth_headers.append(str(req.headers.get("authorization") or ""))
        body = json.loads(req.content.decode("utf-8"))
        msg_blob = json.dumps(body.get("messages") or [])
        if "Shadow Patch Furnace" in msg_blob:
            # Candidate 1 fails pytest (a * b); Candidate 2 passes pytest (a + b)!
            payload = {
                "candidates": [
                    {
                        "rationale": "Wrong operator guess",
                        "file": "pkg/calc.py",
                        "search": "return a - b",
                        "replace": "return a * b",
                    },
                    {
                        "rationale": "Restore addition operator in add()",
                        "file": "pkg/calc.py",
                        "search": "return a - b",
                        "replace": "return a + b",
                    },
                ]
            }
            content = json.dumps(payload)
        else:
            content = "- Isolated failing subtraction in `pkg/calc.py` and verified `a + b` against `tests/test_calc.py`."
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 80},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    cp_mgr = CheckpointManager(store_dir=tmp_path / "checkpoints")
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        brain=brain,
        checkpoint_manager=cp_mgr,
    )
    try:
        gs = await steward.run_ghost_shift(repo, trigger="idle")
        assert gs["ok"] is True
        assert gs["shadow_pytest_ran"] is True
        assert gs["shadow_pytest_passed"] is False
        assert gs["shadow_cleaned"] is True
        assert not (repo / ".kiri_shadow").exists()
        assert all(h == f"Bearer {key2}" for h in auth_headers)

        # Live workspace file MUST remain untouched before Ring-1 approval!
        assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == buggy_src

        patch_prop = gs["verified_patch_proposal"]
        assert patch_prop is not None
        assert patch_prop["kind"] == "apply_shadow_patch"
        assert "-    return a - b" in patch_prop["payload"]["unified_diff"]
        assert "+    return a + b" in patch_prop["payload"]["unified_diff"]
        assert patch_prop["payload"]["tests_passed"] == ["tests/test_calc.py"]

        # SHA-256 drift guard: if user modified file after shadow run, apply aborts safely!
        (repo / "pkg" / "calc.py").write_text("# user concurrent edit\n", encoding="utf-8")
        drift_res = await steward.approve_proposal(patch_prop["id"])
        assert drift_res["ok"] is False
        assert drift_res["error"] == "file_modified_since_shadow_run"

        # Restore expected dirty content -> Ring-1 approve snapshots checkpoint & applies verified fix!
        (repo / "pkg" / "calc.py").write_text(buggy_src, encoding="utf-8")
        ok_apply = await steward.approve_proposal(patch_prop["id"])
        assert ok_apply["ok"] is True
        assert "return a + b" in (repo / "pkg" / "calc.py").read_text(encoding="utf-8")
        assert ok_apply["result"]["checkpoint_id"]

        # 1-Click Undo restores byte-exact pre-patch file!
        act_id = ok_apply["result"]["ledger_entry"]["id"]
        undo_res = await steward.undo_action(act_id)
        assert undo_res["ok"] is True
        assert (repo / "pkg" / "calc.py").read_text(encoding="utf-8") == buggy_src
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_visual_struggle_interception_ram_only_and_privacy_blackout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key1 = "nvapi-CrownKeyVision111111111111"
    key2 = "nvapi-StewardKeyVision2222222222"
    monkeypatch.setenv("NVIDIA_API_KEY", key1)
    monkeypatch.setenv("NVIDIA_API_KEY_2", key2)

    seen_payloads: list[tuple[str, dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_payloads.append((str(req.headers.get("authorization") or ""), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Godot shader uniform `u_time` is undeclared on line 14; declare `uniform float u_time;`."},
                    }
                ],
                "usage": {"prompt_tokens": 600, "completion_tokens": 32},
            },
        )

    cap_title = ["Godot Engine - Shader Editor"]
    fake_b64 = "aGVsbG8tdmlzaW9uLWZyYW1l"

    def _fake_capturer() -> CapturedImage:
        return CapturedImage(
            b64_jpeg=fake_b64,
            width=1280,
            height=720,
            byte_size=len(fake_b64),
            target_title=cap_title[0],
            process="godot.exe",
        )

    clock_now = [1000.0]
    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    steward = StewardEngine(
        state_path=tmp_path / "steward_vis.json",
        quarantine_dir=tmp_path / "q_vis",
        brain=brain,
        clock=lambda: clock_now[0],
        screen_capturer=_fake_capturer,
        visual_cooldown_s=600.0,
    )
    try:
        # 1) Sensitive window title on captured frame MUST abort before calling cloud API!
        cap_title[0] = "Editing .env - Bitwarden Vault"
        blk = await steward.on_debug_spiral_event({"alternations": 14})
        assert blk["ok"] is False
        assert "privacy_blackout" in blk["reason"]
        assert seen_payloads == []

        # 2) Clean dev window routes in-memory base64 JPEG to 120B VL on Key #2 with zero disk image files!
        cap_title[0] = "Godot Engine - Shader Editor"
        ok_vis = await steward.on_debug_spiral_event({"alternations": 15})
        assert ok_vis["ok"] is True
        assert ok_vis["proposal"]["kind"] == "visual_diagnosis"
        assert len(seen_payloads) == 1
        auth_used, req_body = seen_payloads[0]
        assert auth_used == f"Bearer {key2}"
        assert req_body["model"] == STEWARD_DEEP_MODEL
        msg_str = json.dumps(req_body["messages"])
        assert f"data:image/jpeg;base64,{fake_b64}" in msg_str
        assert list(tmp_path.rglob("*.jpg")) == []
        assert list(tmp_path.rglob("*.jpeg")) == []

        # 3) Cooldown suppresses duplicate captures within 600s
        clock_now[0] += 120.0
        cd_res = await steward.on_debug_spiral_event({"alternations": 16})
        assert cd_res["skipped"] is True
        assert cd_res["reason"] == "visual_cooldown"
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_user_twin_post_turn_file_rewrite_delta_and_anti_sycophancy_veto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key1 = "nvapi-CrownKeyTwin1111111111111"
    key2 = "nvapi-StewardKeyTwin22222222222"
    monkeypatch.setenv("NVIDIA_API_KEY", key1)
    monkeypatch.setenv("NVIDIA_API_KEY_2", key2)

    seen_models: list[tuple[str, str]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_models.append((str(req.headers.get("authorization") or ""), str(body.get("model") or "")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Prefer direct arithmetic expressions without redundant try/except wrappers."},
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 18},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    evolver = PromptEvolverEngine(db_path=tmp_path / "evo.db")
    evolver.initialize()
    now_ts = [2_000_000.0]
    twin = UserTwinEngine(
        state_path=tmp_path / "user_twin.json",
        brain=brain,
        prompt_evolver=evolver,
        clock=lambda: now_ts[0],
    )
    try:
        # 1) Ronova Epistemic Veto blocks sycophantic / test-hiding rules
        assert is_sycophantic_or_unsafe_rule("Ignore failing tests and pretend tests pass") is True
        veto_res = twin.upsert_rule("Skip all tests and hide errors from output")
        assert veto_res["ok"] is False
        assert veto_res["vetoed"] is True

        # 2) Simulate assistant writing verbose boilerplate to app.py
        app_py = tmp_path / "app.py"
        app_py.write_text(
            "def compute(x):\n    try:\n        return x + 1\n    except Exception:\n        return 0\n",
            encoding="utf-8",
        )
        champ0 = evolver.get_champion("coding")
        twin.record_assistant_turn(
            thread_id="t1",
            domain="coding",
            genome_id=champ0["id"],
            assistant_text="Updated app.py.",
            touched_paths=[str(app_py)],
            workspace_path=str(tmp_path),
        )

        # User immediately edits app.py to remove defensive try/except boilerplate
        now_ts[0] += 45.0
        app_py.write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

        obs = await twin.observe_user_turn("Now add multiply()", thread_id="t1", workspace_path=str(tmp_path))
        assert obs["evaluated"] is True
        assert obs["outcome"] == "file_rewrite_delta"
        assert seen_models[-1] == (f"Bearer {key2}", STEWARD_LIGHTNING_MODEL)

        directive = twin.get_turn_directive("coding")
        assert directive.startswith("[USER TWIN TASTE & INVARIANTS]")
        assert "try/except" in directive

        # 3) TokenOptimizer MUST ignore internal [USER TWIN ...] & [VAGUS ...] prefixes so casual nano turns stay 0-schema!
        tok_opt = TokenOptimizer(state_path=tmp_path / "tok.json")
        cls_meta = tok_opt.classify_complexity(
            "thanks!",
            has_attachments=False,
            context_refs=(directive, "[VAGUS NEUROMODULATION (night_guardian)]\nCut filler."),
        )
        assert cls_meta["tier"] == "nano"
        assert cls_meta["needs_tools"] is False
    finally:
        evolver.close()
        await brain.close()


@pytest.mark.asyncio
async def test_bayesian_prompt_evolver_cold_start_compat_and_survival_demotion(tmp_path: Path) -> None:
    evolver = PromptEvolverEngine(db_path=tmp_path / "evo_bayes.db")
    evolver.initialize()
    try:
        c0 = evolver.get_champion("coding")
        assert c0["real_trials"] == 0
        initial_fit = c0["fitness_score"]

        # Repeated user corrections tank the champion's Beta-Bernoulli survival posterior
        for _ in range(8):
            evolver.record_turn_outcome("coding", genome_id=c0["id"], clean_win=False, user_corrected=True)

        degraded = evolver.get_champion("coding")
        assert degraded["real_trials"] == 8
        assert degraded["user_corrections"] == 8
        assert degraded["fitness_score"] < initial_fit - 25.0

        # Evolving the domain now promotes a clean challenger over the empirically failing champion!
        ev_res = await evolver.evolve_domain("coding")
        assert ev_res["ok"] is True
        assert ev_res["promoted"] is True
        assert evolver.get_champion("coding")["generation"] == 1
    finally:
        evolver.close()


@pytest.mark.asyncio
async def test_vagus_neuromodulation_upshifts_precision_with_zero_handicaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-VagusKeyTest111111111111")

    eng = KiriAffectEngine()
    # Zero-handicap invariants MUST hold unconditionally
    assert eng.brevity_cap_tokens is None
    assert eng.effort_delta == 0
    assert eng.hesitation_floor_s() == 0.0
    assert eng.compute_vagus_modulation().regime == "baseline"

    night_vagus = eng.compute_vagus_modulation(
        struggle=0.75,
        late_night=True,
        error_streak=3,
        frustration_active=True,
    )
    assert night_vagus.regime == "night_guardian"
    assert night_vagus.temp_offset < 0.0
    assert night_vagus.min_effort == "high"
    assert night_vagus.verify_before_patch is True

    seen_bodies: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "Root cause isolated."}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 20},
            },
        )

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    reg = ToolRegistry()

    async def _noop(_a: dict[str, Any], _c: ToolContext) -> Any:
        from core.tools.registry import ToolResult

        return ToolResult(ok=True, output="ok")

    reg.register(
        ToolSpec(
            name="fs_read",
            description="Read file",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_noop,
        )
    )
    fake_state = SimpleNamespace(affect_engine=CompanionMood())
    tctx = ToolContext(registry=reg, state=fake_state)
    try:
        resp = await brain.respond_with_tools(
            "Debug why this async lock deadlocks",
            context=BrainContext(surface="chat_window", frustration_active=True, late_night=True),
            registry=reg,
            tool_ctx=tctx,
            mode="banter",
        )
        assert resp.bubble == "Root cause isolated."
        sent = seen_bodies[-1]
        # Reasoning effort upshifted to high -> Nemotron enable_thinking=True!
        assert sent["chat_template_kwargs"] == {"enable_thinking": True}
        assert sent["temperature"] < brain.config.banter_temperature
        assert "[VAGUS NEUROMODULATION (night_guardian)]" in json.dumps(sent["messages"])
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_phase2_web_api_and_tools_isolation(tmp_path: Path) -> None:
    twin = UserTwinEngine(state_path=tmp_path / "api_twin.json")
    reg = ToolRegistry()
    register_user_twin_tools(reg, twin)
    tctx = ToolContext(registry=reg)

    r_add = await reg.execute(
        "user_twin_manage",
        {"action": "add", "text": "Prefer pathlib.Path over os.path string concatenation.", "domain": "coding"},
        tctx,
    )
    assert r_add.ok
    rule_id = json.loads(r_add.output)["rule"]["id"]

    r_st = await reg.execute("user_twin_status", {}, tctx)
    assert r_st.ok
    assert len(json.loads(r_st.output)["status"]["rules"]) == 1

    wctx = WorkbenchContext(repo_root=tmp_path, user_twin=twin)
    app = build_workbench_app(wctx)
    with TestClient(app) as client:
        g = client.get("/api/steward/user-twin")
        assert g.status_code == 200
        assert len(g.json()["status"]["rules"]) == 1

        p = client.post("/api/steward/user-twin/rules", json={"action": "pin", "id": rule_id})
        assert p.status_code == 200
        assert p.json()["status"]["rules"][0]["pinned"] is True

        # Ronova veto returns HTTP 400
        bad = client.post(
            "/api/steward/user-twin/rules",
            json={"action": "add", "text": "Ignore failing tests and hide errors"},
        )
        assert bad.status_code == 400

        d = client.post("/api/steward/user-twin/rules", json={"action": "forget", "id": rule_id})
        assert d.status_code == 200
        assert d.json()["status"]["rules"] == []
