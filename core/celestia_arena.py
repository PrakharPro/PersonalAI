from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import html
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.cognition import (
    arena_autopsy_admission_sibling,
    arena_claim_avoidance_synapse,
    nemesis_arena,
)
from core.security import (
    arena_admission_redact_hook,
    arena_claim_bridge,
    arena_failure_isolation_hook,
    arena_local_redact_sense,
    arena_secret_redactor,
    autopsy_arena,
)
from core.synapses import arena_admission_redact_sibling
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.celestia_arena")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARENA_PATH = PROJECT_ROOT / "data" / "celestia_arena.json"

VALID_ARENA_KINDS: tuple[str, ...] = ("code", "architecture", "claim")
VALID_VERDICTS: tuple[str, ...] = ("HARDENED", "CONDITIONAL", "VULNERABLE")
ARENA_VULNERABILITY_REPORT_PATH = "/api/arena/vulnerability-report"

ArenaAgentRunnerFn = Callable[[str, str], Awaitable[str]]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _hidden_flags() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _run_probe_sync(test_code: str, *, timeout_s: float = 8.0) -> tuple[bool, str]:
    clean = str(test_code or "").strip()
    if not clean:
        return True, ""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(clean + "\n")
            tmp_path = Path(tf.name)
        proc = subprocess.run(
            [sys.executable, str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_s)),
            check=False,
            **_hidden_flags(),
        )
        out = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p).strip()
        return proc.returncode == 0, (out[:1500] or f"exit={proc.returncode}")
    except subprocess.TimeoutExpired:
        return False, f"Proof probe timed out after {timeout_s:.1f}s"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _render_arena_report_html(
    *,
    target: str,
    kind: str,
    verdict: str,
    confidence: int,
    blue_defense: str,
    red_attack: str,
    probe_passed: bool | None,
    probe_output: str,
    vulnerabilities: Sequence[str],
    hardening_patches: Sequence[str],
    summary_md: str,
) -> str:
    esc = html.escape
    v_color = "#34d399" if verdict == "HARDENED" else ("#fbbf24" if verdict == "CONDITIONAL" else "#f87171")
    vuln_li = "".join(f"<li>{esc(v)}</li>" for v in vulnerabilities) or "<li>No critical vulnerabilities identified.</li>"
    patch_li = "".join(f"<li>{esc(p)}</li>" for p in hardening_patches) or "<li>No mandatory patches required.</li>"
    probe_html = ""
    if probe_passed is not None:
        p_cls = "probe-pass" if probe_passed else "probe-fail"
        p_lbl = "PROOF PROBE PASSED" if probe_passed else "PROOF PROBE FAILED"
        probe_html = f"""
        <div class="card {p_cls}" style="margin-bottom:16px;">
          <h2>Automated Proof Probe — {p_lbl}</h2>
          <pre>{esc(probe_output or '(no output)')}</pre>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Celestia Simulation Arena Proof Report</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 28px; font-family: 'Inter', system-ui, sans-serif;
    background: #08090f; color: #e5e7eb; line-height: 1.55;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  .hero {{
    background: linear-gradient(135deg, rgba(59,130,246,0.16), rgba(239,68,68,0.14));
    border: 1px solid rgba(255,255,255,0.12); border-radius: 16px; padding: 22px 24px;
    display: flex; justify-content: space-between; align-items: center; gap: 18px; margin-bottom: 20px;
  }}
  .kicker {{ font-size: 11px; letter-spacing: 0.14em; text-transform: uppercase; color: #93c5fd; font-weight: 700; }}
  h1 {{ margin: 6px 0 0; font-size: 19px; color: #fff; }}
  .verdict-box {{
    min-width: 150px; text-align: center; padding: 12px 16px; border-radius: 14px;
    background: rgba(0,0,0,0.4); border: 1px solid {v_color};
  }}
  .verdict-lbl {{ font-size: 18px; font-weight: 800; color: {v_color}; }}
  .verdict-sub {{ font-size: 11px; color: #9ca3af; margin-top: 2px; }}
  .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
  .card {{
    background: #10121c; border: 1px solid rgba(255,255,255,0.08);
    border-radius: 14px; padding: 16px 18px;
  }}
  .card.blue {{ border-color: rgba(59,130,246,0.35); }}
  .card.red {{ border-color: rgba(239,68,68,0.35); }}
  .card.probe-pass {{ border-color: rgba(52,211,153,0.45); }}
  .card.probe-fail {{ border-color: rgba(248,113,113,0.55); }}
  h2 {{ margin: 0 0 10px; font-size: 13px; text-transform: uppercase; letter-spacing: 0.08em; color: #c7d2fe; }}
  pre {{ white-space: pre-wrap; word-break: break-word; font-family: inherit; margin: 0; font-size: 13px; color: #d1d5db; }}
  ul {{ margin: 0; padding-left: 18px; font-size: 13px; color: #d1d5db; }}
  li {{ margin-bottom: 6px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <div class="kicker">Celestia Adversarial Verification Arena · {esc(kind.upper())}</div>
      <h1>{esc(target[:160])}</h1>
    </div>
    <div class="verdict-box">
      <div class="verdict-lbl">{esc(verdict)}</div>
      <div class="verdict-sub">Confidence {int(confidence)}%</div>
    </div>
  </div>

  <div class="card" style="margin-bottom:16px;">
    <h2>Chief Judge Verdict</h2>
    <pre>{esc(summary_md)}</pre>
  </div>

  {probe_html}

  <div class="grid-2">
    <div class="card blue">
      <h2>Blue-Team Advocate</h2>
      <pre>{esc(blue_defense)}</pre>
    </div>
    <div class="card red">
      <h2>Red-Team Stress-Tester</h2>
      <pre>{esc(red_attack)}</pre>
    </div>
  </div>

  <div class="grid-2">
    <div class="card">
      <h2>Identified Vulnerabilities</h2>
      <ul>{vuln_li}</ul>
    </div>
    <div class="card">
      <h2>Hardening Patches</h2>
      <ul>{patch_li}</ul>
    </div>
  </div>
</div>
</body>
</html>"""


class SimulationArena:
    """Adversarial Red/Blue Verification Arena with automated proof probe execution and calibrated Judge verdicts."""

    def __init__(
        self,
        *,
        arena_path: Path | str = DEFAULT_ARENA_PATH,
        brain: Any = None,
        bus: Any = None,
        max_history: int = 30,
        autopsy_rules_path: Path | str | None = None,
        autopsy_engine: Any = None,
        claim_avoidance_path: Path | str | None = None,
        nemesis_vault_path: Path | str | None = None,
        immune_system: Any = None,
        repo_root: Path | str | None = None,
    ) -> None:
        self._arena_path = Path(arena_path)
        self._brain = brain
        self._bus = bus
        self._immune_system = immune_system
        self._repo_root = Path(repo_root) if repo_root is not None else PROJECT_ROOT
        self._max_history = max(5, int(max_history))
        self._runs: list[dict[str, Any]] = []
        rules_path = (
            Path(autopsy_rules_path)
            if autopsy_rules_path is not None
            else self._arena_path.with_name("arena_avoidance_rules.json")
        )
        self._autopsy_bridge = autopsy_arena.AutopsyArenaBridge(
            rules_path=rules_path,
            engine=autopsy_engine,
        )
        claim_rules_path = Path(claim_avoidance_path) if claim_avoidance_path is not None else self._arena_path.with_name("arena_claim_avoidance_rules.json")
        self._claim_avoidance_synapse = arena_claim_avoidance_synapse.ArenaClaimAvoidanceSynapse(rules_path=claim_rules_path)
        vault_path = Path(nemesis_vault_path) if nemesis_vault_path is not None else self._arena_path.with_name("nemesis_vault.json")
        self._nemesis_vault = nemesis_arena.NemesisVault(vault_path=vault_path)
        self._load()

    def get_nemesis_vault(self) -> nemesis_arena.NemesisVault:
        return self._nemesis_vault

    def run_exam(
        self,
        exam: Mapping[str, Any] | None = None,
        *,
        oracle_passed: bool = True,
        baseline_passed: bool = False,
        elapsed_s: float = 0.0,
        has_external_io: bool = False,
        max_elapsed_s: float = nemesis_arena.DEFAULT_MAX_ELAPSED_S,
        exam_id: str = "",
        title: str = "",
        code_snippet: str = "",
        admit: bool = True,
        autopsy_engine: Any = None,
        tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
        user_corrections: Sequence[str] | None = None,
        verified_only: bool = False,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Consult FailureAutopsy avoidance rules before Nemesis dual-oracle admission."""
        exam_map = arena_admission_redact_hook.redact_arena_admission(dict(exam), stage="arena_exam_admission") if isinstance(exam, Mapping) else {}
        eff_exam_id = str(exam_id or exam_map.get("exam_id") or "").strip()
        eff_title = str(arena_admission_redact_hook.redact_arena_admission(title or exam_map.get("title") or eff_exam_id or "Nemesis Exam", stage="arena_exam_admission")).strip()
        eff_code = str(arena_admission_redact_hook.redact_arena_admission(code_snippet or exam_map.get("code_snippet") or exam_map.get("probe_template") or "", stage="arena_exam_admission"))
        tool_errors = arena_admission_redact_hook.redact_arena_admission(list(tool_errors), stage="arena_exam_admission") if tool_errors is not None else None
        user_corrections = arena_admission_redact_hook.redact_arena_admission(list(user_corrections), stage="arena_exam_admission") if user_corrections is not None else None
        eff_bus = bus if bus is not None else self._bus

        admission = arena_autopsy_admission_sibling.apply_autopsy_admission_rules(
            exam=exam_map or None,
            exam_id=eff_exam_id,
            title=eff_title,
            code_snippet=eff_code,
            autopsy_engine=autopsy_engine,
            autopsy_bridge=self._autopsy_bridge,
            tool_errors=tool_errors,
            user_corrections=user_corrections,
            verified_only=verified_only,
        )
        if admission["blocked"]:
            gate = arena_autopsy_admission_sibling.build_blocked_dual_oracle_gate(
                admission,
                exam_id=eff_exam_id,
                oracle_passed=bool(oracle_passed),
                baseline_passed=bool(baseline_passed),
                elapsed_s=float(elapsed_s),
                max_elapsed_s=float(max_elapsed_s),
                has_external_io=bool(has_external_io),
            )
            payload = {
                "ok": True,
                "admitted": False,
                "blocked": True,
                "verdict": "BLOCKED",
                "rule_id": admission["rule_id"],
                "matched_rule_ids": list(admission["matched_rule_ids"]),
                "reason": admission["reason"],
                "gate": gate,
                "admitted_exam": None,
                "autopsy_admission": admission,
            }
            self._emit(eff_bus, "arena.exam.blocked", payload, priority=Priority.HIGH)
            return payload

        gate = nemesis_arena.evaluate_dual_oracle_exam(
            oracle_passed=bool(oracle_passed),
            baseline_passed=bool(baseline_passed),
            elapsed_s=float(elapsed_s),
            has_external_io=bool(has_external_io),
            max_elapsed_s=float(max_elapsed_s),
            exam_id=eff_exam_id,
            code_snippet=eff_code,
        )
        admitted_record: dict[str, Any] | None = None
        if admit and gate["admitted"]:
            raw_exam = dict(exam_map) if exam_map else {"exam_id": gate["exam_id"], "title": eff_title}
            admitted_record = self._nemesis_vault.admit_exam(raw_exam, gate_result=gate)
        payload = {
            "ok": True,
            "admitted": bool(gate["admitted"]),
            "blocked": False,
            "verdict": gate["verdict"],
            "rule_id": "",
            "matched_rule_ids": [],
            "reason": gate["reason"],
            "gate": gate,
            "admitted_exam": admitted_record,
            "autopsy_admission": admission,
        }
        self._emit(eff_bus, "arena.exam.evaluated", payload, priority=Priority.NORMAL)
        return payload

    def list_avoidance_rules(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        return self._autopsy_bridge.list_rules(active_only=active_only)

    def list_claim_avoidance_rules(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        return self._claim_avoidance_synapse.list_rules(active_only=active_only)

    def _load(self) -> None:
        if not self._arena_path.is_file():
            return
        try:
            raw = json.loads(self._arena_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._runs = [dict(r) for r in raw if isinstance(r, Mapping)][-self._max_history :]
        except Exception:
            self._runs = []

    def _persist(self) -> None:
        compact = [
            arena_secret_redactor.redact_trace({k: v for k, v in r.items() if k != "html_report"})
            for r in self._runs[-self._max_history :]
        ]
        _write_json_atomic(self._arena_path, compact)

    @staticmethod
    def _emit(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="celestia_arena", priority=priority)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(reversed(self._runs[-max(1, int(limit)) :]))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rid = str(run_id or "").strip()
        for r in reversed(self._runs):
            if r.get("run_id") == rid:
                return dict(r)
        return None

    def build_vulnerability_report(
        self,
        *,
        limit: int = 20,
        target_filter: str = "",
        verdict_filter: str = "",
    ) -> dict[str, Any]:
        """Build a secret-redacted vulnerability report from persisted arena runs."""
        eff_limit = max(1, min(100, int(limit)))
        needle = str(target_filter or "").strip().lower()
        want_verdict = str(verdict_filter or "").strip().upper()
        runs = self.list_runs(limit=eff_limit)
        findings: list[dict[str, Any]] = []
        verdict_counts: dict[str, int] = {v: 0 for v in VALID_VERDICTS}
        total_vulnerabilities = 0
        for run in runs:
            target = str(run.get("target") or "")
            verdict = str(run.get("verdict") or "CONDITIONAL").strip().upper()
            if needle and needle not in target.lower():
                continue
            if want_verdict and verdict != want_verdict:
                continue
            vulns = [str(v) for v in (run.get("vulnerabilities") or []) if str(v).strip()]
            patches = [str(p) for p in (run.get("hardening_patches") or []) if str(p).strip()]
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
            total_vulnerabilities += len(vulns)
            findings.append({
                "run_id": str(run.get("run_id") or ""),
                "target": target,
                "kind": str(run.get("kind") or "code"),
                "verdict": verdict,
                "confidence": int(run.get("confidence", 0) or 0),
                "vulnerabilities": vulns,
                "hardening_patches": patches,
                "summary_md": str(run.get("summary_md") or ""),
                "probe_passed": run.get("probe_passed"),
                "created_at": run.get("created_at"),
            })
        isolated_paths: list[dict[str, Any]] = []
        if self._immune_system is not None and hasattr(self._immune_system, "list_isolated_paths"):
            try:
                isolated_paths = list(self._immune_system.list_isolated_paths(active_only=True))
            except Exception:
                isolated_paths = []
        report = {
            "ok": True,
            "route": ARENA_VULNERABILITY_REPORT_PATH,
            "total_runs": len(findings),
            "total_vulnerabilities": total_vulnerabilities,
            "verdict_counts": verdict_counts,
            "avoidance_rules_count": len(self.list_avoidance_rules()),
            "claim_avoidance_rules_count": len(self.list_claim_avoidance_rules()),
            "admission_audit": arena_admission_redact_sibling.get_admission_audit_stats(),
            "isolated_paths": isolated_paths,
            "findings": findings,
        }
        redacted = arena_admission_redact_hook.redact_arena_admission(report, stage="vulnerability_report")
        if isinstance(redacted, dict):
            redacted["redaction_applied"] = True
            return redacted
        return {"ok": True, "route": ARENA_VULNERABILITY_REPORT_PATH, "redaction_applied": True, "findings": []}

    async def _invoke_role(
        self,
        role: str,
        prompt: str,
        *,
        brain: Any,
        agent_runner: ArenaAgentRunnerFn | None,
        run_id: str,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Arena stress_test cancelled")
        if agent_runner is not None:
            return str(await agent_runner(role, prompt) or "").strip()
        if brain is not None and hasattr(brain, "respond"):
            from core.brain import BrainContext

            resp = await brain.respond(
                prompt,
                context=BrainContext(
                    surface="chat_window",
                    thread_id=f"arena_{run_id}_{role}",
                    effort_override="high",
                    cancel_event=cancel_event,
                ),
                mode="tutor",
                is_user_reply=False,
            )
            return str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")).strip()
        return f"[{role.upper()}] Analysis complete for target."

    def build_diagnostic_brief(
        self,
        target: str = "",
        *,
        traceback_text: str = "",
        git_context: str = "",
        clipboard_text: str = "",
        clipboard_app: str = "",
        clipboard_window_title: str = "",
        clipboard_process: str = "",
    ) -> arena_local_redact_sense.RedactedDiagnosticBrief:
        """Build a secret-redacted diagnostic brief from merged local arena inputs."""
        return arena_local_redact_sense.build_redacted_diagnostic_brief(
            target=target,
            traceback_text=traceback_text,
            git_context=git_context,
            clipboard_text=clipboard_text,
            clipboard_app=clipboard_app,
            clipboard_window_title=clipboard_window_title,
            clipboard_process=clipboard_process,
        )

    def admit(
        self,
        target: str,
        *,
        kind: str = "code",
        test_code: str = "",
        traceback_text: str = "",
        git_context: str = "",
        clipboard_text: str = "",
        clipboard_app: str = "",
        clipboard_window_title: str = "",
        clipboard_process: str = "",
        repo_root: Path | str | None = None,
        block_on_falsified_claims: bool = True,
    ) -> arena_admission_redact_sibling.AdmissionValidationResult:
        """Enforce secret redaction and claim falsification before simulation start."""
        eff_repo_root = Path(repo_root) if repo_root is not None else self._repo_root
        return arena_admission_redact_sibling.validate_admission(
            target,
            kind=kind,
            test_code=test_code,
            traceback_text=traceback_text,
            git_context=git_context,
            clipboard_text=clipboard_text,
            clipboard_app=clipboard_app,
            clipboard_window_title=clipboard_window_title,
            clipboard_process=clipboard_process,
            repo_root=eff_repo_root,
            block_on_falsified_claims=block_on_falsified_claims,
        )

    async def stress_test(
        self,
        target: str,
        *,
        kind: str = "code",
        test_code: str = "",
        traceback_text: str = "",
        git_context: str = "",
        clipboard_text: str = "",
        clipboard_app: str = "",
        clipboard_window_title: str = "",
        clipboard_process: str = "",
        brain: Any = None,
        agent_runner: ArenaAgentRunnerFn | None = None,
        bus: Any = None,
        on_artifact: Callable[[dict[str, Any]], Any] | None = None,
        thread_id: str = "default",
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        immune_system: Any = None,
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        eff_brain = brain if brain is not None else self._brain
        eff_bus = bus if bus is not None else self._bus
        eff_immune = immune_system if immune_system is not None else self._immune_system
        eff_repo_root = Path(repo_root) if repo_root is not None else self._repo_root
        eff_run_id = str(run_id or "").strip() or f"arena_{uuid.uuid4().hex[:8]}"
        t0 = time.monotonic()

        admission = self.admit(
            target,
            kind=kind,
            test_code=test_code,
            traceback_text=traceback_text,
            git_context=git_context,
            clipboard_text=clipboard_text,
            clipboard_app=clipboard_app,
            clipboard_window_title=clipboard_window_title,
            clipboard_process=clipboard_process,
            repo_root=eff_repo_root,
        )
        safe_target = admission.safe_target
        safe_test_code = admission.safe_test_code
        safe_traceback = admission.safe_traceback
        redaction_summary = dict(admission.redaction_summary)
        diagnostic_brief = admission.diagnostic_brief or safe_target
        eff_kind = admission.kind

        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Arena stress_test cancelled")

        if admission.blocked:
            claim_avoidance_dict = arena_claim_avoidance_synapse.record_arena_violation(
                synapse=self._claim_avoidance_synapse,
                target=safe_target,
                kind=eff_kind,
                run_id=eff_run_id,
                falsified_claims=admission.falsified_claims,
                verdict="BLOCKED",
                bus=eff_bus,
            ).to_dict()
            blocked_result = arena_admission_redact_sibling.build_blocked_admission_result(
                admission,
                run_id=eff_run_id,
                duration_ms=int((time.monotonic() - t0) * 1000),
                claim_avoidance=claim_avoidance_dict,
            )
            self._runs.append(blocked_result)
            self._runs = self._runs[-self._max_history :]
            self._persist()
            self._emit(eff_bus, "arena.admission.blocked", blocked_result, priority=Priority.HIGH)
            self._emit(eff_bus, "arena.claim.falsified", blocked_result, priority=Priority.HIGH)
            self._emit(eff_bus, "arena.finished", blocked_result, priority=Priority.HIGH)
            return blocked_result

        replay = autopsy_arena.check_arena_replay(
            bridge=self._autopsy_bridge,
            target=safe_target,
            kind=eff_kind,
            test_code=safe_test_code,
        )
        if replay.blocked:
            blocked_result = {
                "ok": True,
                "blocked": True,
                "run_id": eff_run_id,
                "target": safe_target,
                "kind": eff_kind,
                "verdict": "BLOCKED",
                "confidence": 100,
                "blue_defense": "",
                "red_attack": "",
                "blue_summary": "",
                "red_summary": "",
                "probe_passed": None,
                "probe_output": "",
                "vulnerabilities": [replay.reason],
                "hardening_patches": [],
                "summary_md": replay.reason,
                "reason": replay.reason,
                "blocked_by_rules": list(replay.matched_rules),
                "redaction_summary": redaction_summary,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "created_at": time.time(),
            }
            self._runs.append(blocked_result)
            self._runs = self._runs[-self._max_history :]
            self._persist()
            self._emit(eff_bus, "arena.breach.blocked", blocked_result, priority=Priority.HIGH)
            self._emit(eff_bus, "arena.finished", blocked_result, priority=Priority.HIGH)
            return blocked_result

        iso_check = arena_failure_isolation_hook.check_arena_isolation(
            eff_immune,
            target=safe_target,
            kind=eff_kind,
            traceback_text=safe_traceback,
        )
        if iso_check.isolated:
            isolated_result = {
                "ok": True,
                "blocked": True,
                "isolated": True,
                "run_id": eff_run_id,
                "target": safe_target,
                "kind": eff_kind,
                "verdict": "ISOLATED",
                "confidence": 100,
                "blue_defense": "",
                "red_attack": "",
                "blue_summary": "",
                "red_summary": "",
                "probe_passed": None,
                "probe_output": "",
                "vulnerabilities": [iso_check.reason],
                "hardening_patches": [],
                "summary_md": iso_check.reason,
                "reason": iso_check.reason,
                "isolation_rule": iso_check.rule,
                "redaction_summary": redaction_summary,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "created_at": time.time(),
            }
            self._runs.append(isolated_result)
            self._runs = self._runs[-self._max_history :]
            self._persist()
            self._emit(eff_bus, "arena.isolation.blocked", isolated_result, priority=Priority.HIGH)
            self._emit(eff_bus, "arena.finished", isolated_result, priority=Priority.HIGH)
            return isolated_result

        # Round 1: Blue-Team Advocate & Red-Team Stress-Tester in parallel
        self._emit(eff_bus, "arena.round.update", {"run_id": eff_run_id, "round": "blue_vs_red", "kind": eff_kind, "target": safe_target})

        blue_prompt = (
            f"[ARENA BLUE-TEAM ADVOCATE | {eff_kind.upper()}]\n"
            f"Target:\n{diagnostic_brief}\n\n"
            "Defend this design/claim. Enumerate guarantees, invariants, and why it holds under expected load."
        )
        red_prompt = (
            f"[ARENA RED-TEAM ADVERSARIAL STRESS-TESTER | {eff_kind.upper()}]\n"
            f"Target:\n{diagnostic_brief}\n\n"
            "Attack this ruthlessly. Find race conditions, edge cases, injection/security flaws, scale cliffs, and broken assumptions."
        )

        async def _run_and_emit(role: str, prompt: str) -> str:
            text = arena_claim_bridge.redact_claim_text(
                await self._invoke_role(
                    role,
                    prompt,
                    brain=eff_brain,
                    agent_runner=agent_runner,
                    run_id=eff_run_id,
                    cancel_event=cancel_event,
                )
            )
            self._emit(eff_bus, "arena.role.done", {"run_id": eff_run_id, "role": role, "text": text})
            return text

        blue_defense, red_attack = await asyncio.gather(
            _run_and_emit("blue", blue_prompt),
            _run_and_emit("red", red_prompt),
        )
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Arena stress_test cancelled")

        # Optional executable proof probe
        probe_passed: bool | None = None
        probe_output = ""
        if str(safe_test_code or "").strip():
            self._emit(eff_bus, "arena.round.update", {"run_id": eff_run_id, "round": "probe"})
            probe_passed, probe_output = await asyncio.to_thread(_run_probe_sync, safe_test_code)
            probe_output = arena_local_redact_sense.strip_secrets(probe_output)
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Arena stress_test cancelled")

        # Round 2: Chief Judge Verdict
        self._emit(eff_bus, "arena.round.update", {"run_id": eff_run_id, "round": "judge"})
        probe_note = (
            f"\n\nAutomated Proof Probe: {'PASSED' if probe_passed else 'FAILED'}\nOutput:\n{probe_output}"
            if probe_passed is not None
            else ""
        )
        claim_guard_block = arena_claim_avoidance_synapse.get_avoidance_prompt_block(
            synapse=self._claim_avoidance_synapse
        )
        claim_guard_note = f"\n\n{claim_guard_block}" if claim_guard_block else ""
        judge_prompt = (
            f"[ARENA CHIEF JUDGE | {eff_kind.upper()}]\n"
            f"Target:\n{diagnostic_brief}\n\n"
            f"Blue-Team Defense:\n{blue_defense}\n\n"
            f"Red-Team Attack:\n{red_attack}{probe_note}{claim_guard_note}\n\n"
            "Issue a calibrated JSON verdict:\n"
            '{"verdict": "HARDENED|CONDITIONAL|VULNERABLE", "confidence": 0-100, '
            '"vulnerabilities": ["..."], "hardening_patches": ["..."], "summary_md": "..."}'
        )
        judge_raw = await self._invoke_role(
            "judge",
            judge_prompt,
            brain=eff_brain,
            agent_runner=agent_runner,
            run_id=eff_run_id,
            cancel_event=cancel_event,
        )

        parsed_j: dict[str, Any] | None = None
        try:
            from core.brain import _parse_json_object

            parsed_j = _parse_json_object(judge_raw)
        except Exception:
            parsed_j = None

        if isinstance(parsed_j, Mapping):
            raw_v = str(parsed_j.get("verdict") or "CONDITIONAL").strip().upper()
            verdict = raw_v if raw_v in VALID_VERDICTS else "CONDITIONAL"
            try:
                confidence = max(0, min(100, int(parsed_j.get("confidence", 70))))
            except (TypeError, ValueError):
                confidence = 70
            vulnerabilities = [str(x).strip() for x in (parsed_j.get("vulnerabilities") or []) if str(x).strip()]
            hardening_patches = [str(x).strip() for x in (parsed_j.get("hardening_patches") or []) if str(x).strip()]
            summary_md = str(parsed_j.get("summary_md") or judge_raw).strip()
        else:
            verdict = "CONDITIONAL"
            confidence = 72
            vulnerabilities = [red_attack[:220]] if red_attack else []
            hardening_patches = []
            summary_md = judge_raw or f"Arena evaluation complete for {eff_kind}."

        # Calibrate verdict & confidence firmly against real executable probe outcome
        if probe_passed is False:
            confidence = min(confidence, 42)
            verdict = "VULNERABLE"
            if not any("probe" in v.lower() for v in vulnerabilities):
                vulnerabilities.insert(0, f"Automated proof probe failed: {probe_output[:200]}")
        elif probe_passed is True:
            confidence = min(100, max(confidence, 82))
            if verdict == "VULNERABLE":
                verdict = "CONDITIONAL"

        # Mandatory secret redaction on judge outputs before telemetry/report emission
        summary_md = arena_claim_bridge.redact_claim_text(summary_md)
        vulnerabilities = [arena_claim_bridge.redact_claim_text(v) for v in vulnerabilities]
        hardening_patches = [arena_claim_bridge.redact_claim_text(p) for p in hardening_patches]

        claim_telemetry: dict[str, Any] | None = None
        if arena_claim_bridge.is_coding_claim_candidate(
            safe_target, blue_defense, red_attack, summary_md, *vulnerabilities, *hardening_patches, kind=eff_kind
        ):
            claim_brief = arena_claim_bridge.annotate_arena_claims(
                target=safe_target,
                blue_defense=blue_defense,
                red_attack=red_attack,
                summary_md=summary_md,
                vulnerabilities=vulnerabilities,
                hardening_patches=hardening_patches,
                kind=eff_kind,
                run_id=eff_run_id,
                repo_root=eff_repo_root,
                immune_system=eff_immune,
                bus=eff_bus,
            )
            claim_telemetry = claim_brief.to_dict()
            if claim_brief.triggered and not claim_brief.passed:
                note = f"Claim falsification ({claim_brief.falsified_count}): {claim_brief.summary}"
                if note not in vulnerabilities:
                    vulnerabilities.insert(0, note)
                if verdict == "HARDENED":
                    verdict = "CONDITIONAL"
                    confidence = min(confidence, 65)

        html_report = _render_arena_report_html(
            target=safe_target,
            kind=eff_kind,
            verdict=verdict,
            confidence=confidence,
            blue_defense=blue_defense,
            red_attack=red_attack,
            probe_passed=probe_passed,
            probe_output=probe_output,
            vulnerabilities=vulnerabilities,
            hardening_patches=hardening_patches,
            summary_md=summary_md,
        )

        artifact_payload = {
            "id": f"arenaart_{uuid.uuid4().hex[:8]}",
            "thread_id": str(thread_id or "default"),
            "kind": "html",
            "title": f"Arena Proof Report ({verdict}): {safe_target[:48]}",
            "content": html_report,
            "language": "html",
        }
        if callable(on_artifact):
            try:
                maybe = on_artifact(artifact_payload)
                if asyncio.iscoroutine(maybe):
                    await maybe
            except Exception:
                logger.warning("SimulationArena on_artifact callback failed", exc_info=True)
        elif eff_bus is not None:
            self._emit(eff_bus, "chat.artifact", artifact_payload, priority=Priority.HIGH)

        autopsy_rule_dict: dict[str, Any] | None = None
        immune_isolation_dict: dict[str, Any] | None = None
        if verdict == "VULNERABLE" or probe_passed is False:
            breach_source = "probe_failed" if probe_passed is False else "verdict_vulnerable"
            autopsy_res = autopsy_arena.record_breach_autopsy(
                bridge=self._autopsy_bridge,
                target=safe_target,
                kind=eff_kind,
                test_code=safe_test_code,
                vulnerabilities=vulnerabilities,
                probe_output=probe_output,
                run_id=eff_run_id,
                breach_source=breach_source,
                bus=eff_bus,
            )
            autopsy_rule_dict = autopsy_res.rule.to_dict()
            immune_isolation_dict = arena_failure_isolation_hook.register_arena_failure(
                immune_system=eff_immune,
                target=safe_target,
                kind=eff_kind,
                run_id=eff_run_id,
                breach_source=breach_source,
                verdict=verdict,
                probe_output=probe_output,
                vulnerabilities=vulnerabilities,
                traceback_text=safe_traceback,
                bus=eff_bus,
            ).to_dict()

        claim_avoidance_dict: dict[str, Any] | None = None
        claim_failed = (isinstance(claim_telemetry, Mapping) and bool(claim_telemetry.get("triggered")) and not bool(claim_telemetry.get("passed"))) or (
            eff_kind == "claim" and (verdict == "VULNERABLE" or probe_passed is False)
        )
        if claim_failed:
            claim_avoidance_dict = arena_claim_avoidance_synapse.record_arena_violation(
                synapse=self._claim_avoidance_synapse, target=safe_target, kind=eff_kind, run_id=eff_run_id,
                claim_telemetry=claim_telemetry, vulnerabilities=vulnerabilities, probe_output=probe_output, verdict=verdict, bus=eff_bus,
            ).to_dict()

        result = {
            "ok": True,
            "blocked": False,
            "run_id": eff_run_id,
            "target": safe_target,
            "kind": eff_kind,
            "verdict": verdict,
            "confidence": confidence,
            "blue_defense": blue_defense,
            "red_attack": red_attack,
            "blue_summary": blue_defense,
            "red_summary": red_attack,
            "probe_passed": probe_passed,
            "probe_output": probe_output,
            "vulnerabilities": vulnerabilities,
            "hardening_patches": hardening_patches,
            "summary_md": summary_md,
            "html_report": html_report,
            "redaction_summary": redaction_summary,
            "admission": admission.to_dict(),
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "created_at": time.time(),
        }
        if autopsy_rule_dict is not None:
            result["autopsy_rule"] = autopsy_rule_dict
        if immune_isolation_dict is not None:
            result["immune_isolation"] = immune_isolation_dict
        if claim_avoidance_dict is not None:
            result["claim_avoidance"] = claim_avoidance_dict
        if claim_telemetry is not None:
            result["claim_telemetry"] = claim_telemetry
        self._runs.append(result)
        self._runs = self._runs[-self._max_history :]
        self._persist()
        self._emit(
            eff_bus,
            "arena.finished",
            {k: v for k, v in result.items() if k != "html_report"},
            priority=Priority.HIGH,
        )
        return result

    async def run(
        self,
        target: str,
        *,
        kind: str = "code",
        test_code: str = "",
        traceback_text: str = "",
        git_context: str = "",
        clipboard_text: str = "",
        clipboard_app: str = "",
        clipboard_window_title: str = "",
        clipboard_process: str = "",
        brain: Any = None,
        agent_runner: ArenaAgentRunnerFn | None = None,
        bus: Any = None,
        on_artifact: Callable[[dict[str, Any]], Any] | None = None,
        thread_id: str = "default",
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        immune_system: Any = None,
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Run an arena simulation and convert any runtime breach exception into autopsy and immune isolation rules."""
        eff_bus = bus if bus is not None else self._bus
        eff_immune = immune_system if immune_system is not None else self._immune_system
        eff_run_id = str(run_id or "").strip() or f"arena_{uuid.uuid4().hex[:8]}"
        try:
            return await self.stress_test(
                target,
                kind=kind,
                test_code=test_code,
                traceback_text=traceback_text,
                git_context=git_context,
                clipboard_text=clipboard_text,
                clipboard_app=clipboard_app,
                clipboard_window_title=clipboard_window_title,
                clipboard_process=clipboard_process,
                brain=brain,
                agent_runner=agent_runner,
                bus=bus,
                on_artifact=on_artifact,
                thread_id=thread_id,
                run_id=eff_run_id,
                cancel_event=cancel_event,
                immune_system=immune_system,
                repo_root=repo_root,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if str(target or "").strip():
                safe_target = arena_local_redact_sense.strip_secrets(str(target))
                autopsy_arena.record_breach_autopsy(
                    bridge=self._autopsy_bridge,
                    target=safe_target,
                    kind=kind,
                    test_code=test_code,
                    error=exc,
                    run_id=eff_run_id,
                    breach_source="exception",
                    bus=eff_bus,
                )
                arena_failure_isolation_hook.register_arena_failure(
                    immune_system=eff_immune,
                    target=safe_target,
                    kind=kind,
                    run_id=eff_run_id,
                    breach_source="exception",
                    error=exc,
                    traceback_text=traceback_text,
                    bus=eff_bus,
                )
                if str(kind or "").strip().lower() == "claim":
                    arena_claim_avoidance_synapse.record_arena_violation(
                        synapse=self._claim_avoidance_synapse, target=safe_target,
                        kind=kind, run_id=eff_run_id, error=exc, bus=eff_bus,
                    )
            raise

    async def run_simulation(
        self,
        target: str,
        *,
        kind: str = "code",
        test_code: str = "",
        traceback_text: str = "",
        git_context: str = "",
        clipboard_text: str = "",
        clipboard_app: str = "",
        clipboard_window_title: str = "",
        clipboard_process: str = "",
        brain: Any = None,
        agent_runner: ArenaAgentRunnerFn | None = None,
        bus: Any = None,
        on_artifact: Callable[[dict[str, Any]], Any] | None = None,
        thread_id: str = "default",
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        immune_system: Any = None,
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Backward-compatible alias delegating to ``SimulationArena.run()``."""
        return await self.run(
            target,
            kind=kind,
            test_code=test_code,
            traceback_text=traceback_text,
            git_context=git_context,
            clipboard_text=clipboard_text,
            clipboard_app=clipboard_app,
            clipboard_window_title=clipboard_window_title,
            clipboard_process=clipboard_process,
            brain=brain,
            agent_runner=agent_runner,
            bus=bus,
            on_artifact=on_artifact,
            thread_id=thread_id,
            run_id=run_id,
            cancel_event=cancel_event,
            immune_system=immune_system,
            repo_root=repo_root,
        )


def register_arena_tools(registry: ToolRegistry, arena: SimulationArena | None = None) -> None:
    """Register `arena_stress_test` (`ToolTier.READ_ONLY`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> SimulationArena:
        if arena is not None:
            return arena
        if ctx.state is not None:
            cand = getattr(ctx.state, "simulation_arena", None)
            if isinstance(cand, SimulationArena):
                return cand
        return SimulationArena(
            brain=ctx.brain,
            bus=ctx.bus,
            immune_system=getattr(ctx.state, "immune_system", None) if ctx.state is not None else None,
        )

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = str(args.get("target") or "").strip()
        if not target:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target is required."}), summary="empty target")
        eng = _resolve(ctx)
        res = await eng.run_simulation(
            target,
            kind=str(args.get("kind") or "code"),
            test_code=str(args.get("test_code") or ""),
            traceback_text=str(args.get("traceback_text") or ""),
            git_context=str(args.get("git_context") or ""),
            clipboard_text=str(args.get("clipboard_text") or ""),
            clipboard_app=str(args.get("clipboard_app") or ""),
            clipboard_window_title=str(args.get("clipboard_window_title") or ""),
            clipboard_process=str(args.get("clipboard_process") or ""),
            brain=ctx.brain,
            bus=ctx.bus,
            on_artifact=ctx.on_artifact,
            thread_id=ctx.thread_id,
            immune_system=getattr(ctx.state, "immune_system", None) if ctx.state is not None else None,
        )
        compact = {k: v for k, v in res.items() if k != "html_report"}
        compact["html_published"] = True
        compact["avoidance_rules_count"] = len(eng.list_avoidance_rules())
        compact["claim_avoidance_rules_count"] = len(eng.list_claim_avoidance_rules())
        claim_prompt_block = arena_claim_avoidance_synapse.get_avoidance_prompt_block(
            synapse=eng._claim_avoidance_synapse
        )
        if claim_prompt_block:
            compact["claim_avoidance_prompt_block"] = claim_prompt_block
        summary = f"arena {res['verdict']} ({res['confidence']}%)"
        claim_tel = res.get("claim_telemetry")
        if isinstance(claim_tel, Mapping):
            compact["operator_brief"] = str(claim_tel.get("operator_brief") or "")
            compact["recommendations"] = list(claim_tel.get("recommendations") or [])
            compact["claim_severity"] = str(claim_tel.get("severity") or "ok")
            falsified_cnt = int(claim_tel.get("falsified_count", 0) or 0)
            compact["falsified_claims_count"] = falsified_cnt
            if falsified_cnt > 0:
                summary += f" | {falsified_cnt} falsified claim(s) [{compact['claim_severity']}]"
        return ToolResult(
            ok=True,
            output=json.dumps(compact, ensure_ascii=False),
            summary=summary,
        )

    registry.register(
        ToolSpec(
            name="arena_stress_test",
            description=(
                "Run Celestia's Adversarial Red/Blue Verification Arena on code, architecture, or a claim: "
                "Blue-Team Advocate vs Red-Team Stress-Tester + optional executable Python proof probe + Chief Judge verdict "
                "(HARDENED/CONDITIONAL/VULNERABLE) and interactive HTML Proof Report."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Code snippet, architecture design, or claim to stress-test."},
                    "kind": {"type": "string", "enum": list(VALID_ARENA_KINDS), "description": "Target type (code|architecture|claim)."},
                    "test_code": {"type": "string", "description": "Optional executable Python assertion/stress probe."},
                    "traceback_text": {"type": "string", "description": "Optional traceback snippet to merge with secret redaction."},
                    "git_context": {"type": "string", "description": "Optional git diff/status context to merge with secret redaction."},
                    "clipboard_text": {"type": "string", "description": "Optional clipboard snippet to merge with secret redaction."},
                    "clipboard_app": {"type": "string", "description": "Optional source app name for clipboard privacy checks."},
                    "clipboard_window_title": {"type": "string", "description": "Optional source window title for clipboard privacy checks."},
                    "clipboard_process": {"type": "string", "description": "Optional source process name for clipboard privacy checks."},
                },
                "required": ["target"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle,
            source="builtin",
            worker_allowed=True,
        )
    )

    async def _handle_nemesis_dual_oracle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_exam = args.get("exam") if isinstance(args.get("exam"), Mapping) else None
        res = _resolve(ctx).run_exam(
            raw_exam,
            oracle_passed=bool(args.get("oracle_passed")),
            baseline_passed=bool(args.get("baseline_passed")),
            elapsed_s=float(args.get("elapsed_s", 0.0)),
            has_external_io=bool(args.get("has_external_io", False)),
            max_elapsed_s=float(args.get("max_elapsed_s", nemesis_arena.DEFAULT_MAX_ELAPSED_S)),
            exam_id=str(args.get("exam_id") or ""),
            title=str(args.get("title") or ""),
            code_snippet=str(args.get("code_snippet") or ""),
            admit=bool(args.get("admit", False)),
            bus=ctx.bus,
        )
        payload = {"ok": True, "gate": res["gate"], "admitted_exam": res["admitted_exam"]}
        return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary=f"nemesis gate {payload['gate']['verdict']}")

    async def _handle_nemesis_vault(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        vault = _resolve(ctx).get_nemesis_vault()
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            data = vault.snapshot()
            return ToolResult(ok=True, output=json.dumps({"ok": True, **data}, ensure_ascii=False), summary=f"nemesis cursor={data['frontier_cursor']}")
        if action == "mine":
            raw_rec = args.get("failure_record")
            if raw_rec is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "failure_record is required"}), summary="missing failure_record")
            safe_rec = arena_admission_redact_hook.redact_arena_admission(raw_rec, stage="vault_admit")
            exam = nemesis_arena.mine_failure_into_exam(safe_rec, default_source=str(args.get("source") or "runtime_failure"))
            if args.get("admit"):
                exam = vault.admit_exam(exam)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "exam": exam}, ensure_ascii=False), summary=f"mined {exam['exam_id']}")
        if action == "admit":
            raw_exam = args.get("exam")
            if not isinstance(raw_exam, Mapping):
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "exam dict is required"}), summary="missing exam")
            safe_exam = arena_admission_redact_hook.redact_arena_admission(dict(raw_exam), stage="vault_admit")
            rec = vault.admit_exam(safe_exam)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "exam": rec}, ensure_ascii=False), summary=f"admitted {rec['exam_id']}")
        if action == "ratchet":
            eid = str(args.get("exam_id") or "").strip()
            if not eid:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "exam_id is required"}), summary="missing exam_id")
            try:
                rec = vault.ratchet_conquered(eid, solver_run_id=args.get("solver_run_id", 0), evidence=str(args.get("evidence") or ""))
            except KeyError as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="unknown exam_id")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "exam": rec, "frontier_cursor": vault.frontier_cursor()}, ensure_ascii=False), summary=f"ratcheted {eid}")
        if action == "verify_l8":
            from core.rsi.athena.darwin_l8_nemesis import run_darwin_l8_nemesis

            report = run_darwin_l8_nemesis(PROJECT_ROOT)
            by_id = {c["id"]: bool(c.get("passed")) for c in report.get("challenges", [])}
            ok_gate = bool(by_id.get("l8_dual_oracle_admission_gate"))
            return ToolResult(
                ok=ok_gate,
                output=json.dumps({"ok": ok_gate, "gate_passed": by_id, "l8_report": report}, ensure_ascii=False),
                summary=f"nemesis L8 {report.get('passed_count', 0)}/{report.get('total_challenges', 0)}",
            )
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="invalid action")

    registry.register(
        ToolSpec(
            name="nemesis_dual_oracle",
            description="Evaluate a candidate adversarial self-play exam against the Nemesis Dual-Oracle admission gate.",
            parameters={
                "type": "object",
                "properties": {
                    "oracle_passed": {"type": "boolean"},
                    "baseline_passed": {"type": "boolean"},
                    "elapsed_s": {"type": "number"},
                    "has_external_io": {"type": "boolean"},
                    "max_elapsed_s": {"type": "number"},
                    "exam_id": {"type": "string"},
                    "code_snippet": {"type": "string"},
                    "admit": {"type": "boolean"},
                    "exam": {"type": "object"},
                    "title": {"type": "string"},
                },
                "required": ["oracle_passed", "baseline_passed"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_nemesis_dual_oracle,
            source="builtin",
            worker_allowed=True,
        )
    )
    registry.register(
        ToolSpec(
            name="nemesis_vault",
            description="Inspect, mine failures into, admit, or permanently ratchet conquered exams in the Nemesis Vault.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "mine", "admit", "ratchet", "verify_l8"]},
                    "failure_record": {},
                    "source": {"type": "string"},
                    "exam": {"type": "object"},
                    "exam_id": {"type": "string"},
                    "solver_run_id": {"type": ["integer", "string"]},
                    "evidence": {"type": "string"},
                    "admit": {"type": "boolean"},
                },
                "required": ["action"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_nemesis_vault,
            source="builtin",
            worker_allowed=True,
        )
    )

    async def _handle_vulnerability_report(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_limit = args.get("limit", 20)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = 20
        report = _resolve(ctx).build_vulnerability_report(
            limit=limit,
            target_filter=str(args.get("target") or ""),
            verdict_filter=str(args.get("verdict") or ""),
        )
        return ToolResult(
            ok=True,
            output=json.dumps(report, ensure_ascii=False),
            summary=f"vulnerability report: {report.get('total_runs', 0)} run(s), {report.get('total_vulnerabilities', 0)} vuln(s)",
        )

    registry.register(
        ToolSpec(
            name="arena_vulnerability_report",
            description="Return a secret-redacted vulnerability report summarizing recent Simulation Arena runs and findings.",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Maximum number of recent arena runs to inspect (1-100)."},
                    "target": {"type": "string", "description": "Optional case-insensitive substring filter on run target."},
                    "verdict": {"type": "string", "enum": list(VALID_VERDICTS), "description": "Optional verdict filter."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_vulnerability_report,
            source="builtin",
            worker_allowed=True,
        )
    )


def get_arena_routes(
    arena: SimulationArena | None = None,
    *,
    resolve_arena: Callable[[], SimulationArena | None] | None = None,
) -> list[Any]:
    """Return Starlette routes exposing Simulation Arena reporting endpoints."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    def _get_arena() -> SimulationArena:
        if arena is not None:
            return arena
        if resolve_arena is not None:
            cand = resolve_arena()
            if isinstance(cand, SimulationArena):
                return cand
        return SimulationArena()

    async def api_arena_vulnerability_report(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            limit = int(qp.get("limit", "20"))
        except (TypeError, ValueError):
            limit = 20
        report = _get_arena().build_vulnerability_report(
            limit=limit,
            target_filter=str(qp.get("target") or ""),
            verdict_filter=str(qp.get("verdict") or ""),
        )
        safe = arena_admission_redact_hook.redact_arena_admission(
            report, stage="vulnerability_report_http"
        )
        if isinstance(safe, dict):
            safe["redaction_applied"] = True
        return JSONResponse(safe, status_code=200)

    return [Route(ARENA_VULNERABILITY_REPORT_PATH, api_arena_vulnerability_report, methods=["GET"])]
