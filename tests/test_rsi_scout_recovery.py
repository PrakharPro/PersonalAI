from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from core.rsi.agy_session import AgyTurnResult
from core.rsi.config import RSIConfig
from core.rsi.scout import RSIScout


class _FakePlanAbortSession:
    """Simulates agy --mode plan aborting with empty response on turn 1, then returning JSON on recovery turn 2."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    async def __aenter__(self) -> _FakePlanAbortSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def send_turn(self, prompt: str, **_kwargs: Any) -> AgyTurnResult:
        self.prompts.append(prompt)
        resp = self._responses.pop(0) if self._responses else ""
        return AgyTurnResult(
            conversation_id="conv_fake",
            status="success",
            response=resp,
            tool_error_steps=("tool:run_command (ERROR): permission denied",) if len(self.prompts) == 1 else (),
        )


def test_rsi_scout_recovers_from_empty_plan_mode_abort(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "no_upgrade_needed": False,
            "proposals": [
                {
                    "backlog_id": 3,
                    "slug": "speculative-key2-error-solver",
                    "title": "Add Speculative Key-2 Background Error Solver",
                    "problem_statement": "Solve IDE/terminal errors proactively on Key-2.",
                    "user_value": "Instant pre-computed fixes for coding struggles.",
                    "proposed_architecture": "Add background solver hook in core/steward.py and core/vision.py.",
                    "files_in_scope": ["core/steward.py", "core/vision.py"],
                    "acceptance_criteria": ["Unit tests pass"],
                }
            ],
        }
    )
    fake_sess = _FakePlanAbortSession(["", payload])
    scout = RSIScout(
        repo_root=tmp_path,
        brain=None,
        memory=None,
        config=RSIConfig(enable_native_fallback=False),
        session_factory=lambda **_kw: fake_sess,
    )
    backlog = [
        {
            "id": 3,
            "priority": 9,
            "source": "user_note",
            "title": "Add Speculative Key-2 Background Error Solver",
            "problem_statement": "Solve IDE/terminal errors proactively on Key-2.",
            "suggested_files": ["core/steward.py", "core/vision.py"],
        }
    ]
    proposals = asyncio.run(
        scout.discover_proposals(
            goal="Execute open backlog #3",
            max_items=3,
            backlog_items=backlog,
        )
    )
    assert len(fake_sess.prompts) == 2
    assert "NEVER invoke `run_command`" in fake_sess.prompts[0]
    assert "Do NOT call `run_command`" in fake_sess.prompts[1]
    assert len(proposals) == 1
    assert proposals[0].backlog_id == 3
    assert proposals[0].slug == "speculative-key2-error-solver"
