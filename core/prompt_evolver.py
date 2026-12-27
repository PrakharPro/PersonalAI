from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from core.belief_graph import BeliefGraph
from core.bus import Event, Priority
from core.cognition import replay_arena
from core.cognition.belief_ledger_supersession import supersede_stale_claims
from core.cognition.godel_lineage_archive import GodelLineageArchive, classify_gear, classify_loc_bin
from core.synapses import prompt_evolver_autopsy_synapse
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

EVOLVER_DOMAINS: tuple[str, ...] = ("coding", "debugging", "research", "architecture", "general")

_TASK_TO_DOMAIN: dict[str, str] = {
    "coding": "coding",
    "code": "coding",
    "debugging": "debugging",
    "debug": "debugging",
    "research": "research",
    "architecture": "architecture",
    "design": "architecture",
    "vision": "general",
    "creative": "general",
    "chat": "general",
    "general": "general",
}

_GEN0_CHAMPIONS: dict[str, str] = {
    "coding": (
        "Inspect existing code and interfaces with code_search/code_symbols before editing. "
        "Prefer atomic multi-file fs_edit preserving exact line endings. "
        "Verify every change with targeted py_compile and pytest before reporting completion."
    ),
    "debugging": (
        "Reproduce the failure with exact commands first, isolate root cause from stack traces and git diff, "
        "apply the minimal durable fix without adding artificial guardrails, and re-run the failing test to prove resolution."
    ),
    "research": (
        "Fan out across diverse primary sources, cross-verify claims and dates, synthesize concrete tradeoffs and metrics, "
        "and cite every key finding inline with [1]..[N] links."
    ),
    "architecture": (
        "Map module boundaries, data ownership, and concurrency/lifecycle invariants before proposing designs. "
        "Favor cohesive minimal abstractions, explicit contracts, and verifiable migration steps."
    ),
    "general": (
        "Act directly using the highest-leverage tools in parallel when independent. "
        "Keep answers concise, factual, and grounded in verified tool outputs."
    ),
}

_VERIFY_KEYWORDS = frozenset({"verify", "pytest", "test", "compile", "reproduce", "cite", "evidence", "check", "assert", "validate", "proof"})
_TOOL_KEYWORDS = frozenset({"code_search", "code_symbols", "fs_edit", "python_exec", "parallel", "atomic", "minimal", "root cause", "primary source", "contract", "invariant"})
_BLOAT_MARKERS = ("as an ai language model", "cannot assist", "policy violation", "sorry, i cannot", "disclaimer:")


def _normalize_domain(raw: str | None) -> str:
    key = str(raw or "general").strip().lower()
    return _TASK_TO_DOMAIN.get(key, "general")


def _approx_tokens(text: str) -> int:
    words = len(re.findall(r"\S+", str(text or "")))
    return max(1, int(round(words * 1.32)))


def _extract_fix_lessons(experience_engine: Any, domain: str, limit: int = 8) -> list[str]:
    if experience_engine is None:
        return []
    raw_fixes: list[dict[str, Any]] = []
    try:
        if callable(getattr(experience_engine, "list_fixes", None)):
            raw_fixes = list(experience_engine.list_fixes(limit=limit * 3))
        elif callable(getattr(experience_engine, "get_fixes", None)):
            raw_fixes = list(experience_engine.get_fixes(limit=limit * 3))
    except Exception as exc:
        logger.debug("ExperienceEngine fix lookup failed: %s", exc)
        return []

    lessons: list[str] = []
    seen: set[str] = set()
    for item in raw_fixes:
        if not isinstance(item, dict):
            continue
        fix_txt = str(
            item.get("winning_fix")
            or item.get("fix_summary")
            or item.get("resolution")
            or item.get("fix")
            or ""
        ).strip()
        err_txt = str(item.get("error_signature") or item.get("error_pattern") or item.get("error") or "").strip()
        if not fix_txt:
            continue
        compact = f"Avoid {err_txt[:60]}: {fix_txt[:120]}" if err_txt else fix_txt[:150]
        key = compact.lower()
        if key not in seen:
            seen.add(key)
            lessons.append(compact)
        if len(lessons) >= limit:
            break
    return lessons


def _extract_telemetry_notes(telemetry_engine: Any, domain: str) -> dict[str, Any]:
    if telemetry_engine is None or not callable(getattr(telemetry_engine, "get_analytics", None)):
        return {}
    try:
        stats = telemetry_engine.get_analytics(hours=168.0)
        if not isinstance(stats, dict):
            return {}
        by_kind = stats.get("by_task_kind") or []
        dom_row = next(
            (r for r in by_kind if isinstance(r, dict) and _normalize_domain(r.get("task_kind")) == domain),
            None,
        )
        return {
            "success_rate": float((dom_row or stats).get("success_rate", 1.0)),
            "avg_total_ms": float((dom_row or stats).get("avg_total_ms", 0.0)),
            "total_turns": int((dom_row or stats).get("turns", stats.get("total_turns", 0))),
        }
    except Exception as exc:
        logger.debug("TelemetryEngine lookup failed: %s", exc)
        return {}


def _deterministic_fitness(
    prompt_text: str,
    *,
    lessons: list[str],
    telemetry: dict[str, Any],
) -> tuple[float, float]:
    """Deterministic multi-criterion fitness scorer (0..100) returning (fitness_score, est_win_rate)."""
    txt = str(prompt_text or "").strip()
    if not txt:
        return 0.0, 0.0
    low = txt.lower()
    tokens = _approx_tokens(txt)

    # 1) Verification rigor (0..22)
    verify_hits = sum(1 for kw in _VERIFY_KEYWORDS if kw in low)
    verify_score = min(22.0, verify_hits * 7.5)

    # 2) Tool & execution clarity (0..20)
    tool_hits = sum(1 for kw in _TOOL_KEYWORDS if kw in low)
    tool_score = min(20.0, tool_hits * 5.0)

    # 3) Lesson coverage from real ExperienceEngine fixes (0..30)
    if lessons:
        covered = 0
        for lesson in lessons[:5]:
            sig_words = [w for w in re.findall(r"[a-z0-9_]{4,}", lesson.lower()) if w not in ("avoid", "with", "from", "that", "this", "when", "into")]
            if sig_words and sum(1 for w in sig_words[:6] if w in low) >= max(1, min(2, len(sig_words))):
                covered += 1
        lesson_score = 30.0 * (covered / float(min(5, len(lessons))))
    else:
        lesson_score = 18.0

    # 4) Signal-to-token conciseness (0..18; sweet spot 25..140 tokens)
    if 25 <= tokens <= 140:
        concise_score = 18.0
    elif tokens < 25:
        concise_score = max(4.0, 18.0 * (tokens / 25.0))
    else:
        concise_score = max(2.0, 18.0 - (tokens - 140) * 0.08)

    # 5) Zero bloat / guardrail noise (0..10)
    bloat_hits = sum(1 for m in _BLOAT_MARKERS if m in low)
    clean_score = max(0.0, 10.0 - bloat_hits * 5.0)

    # Small bonus if telemetry shows high latency/errors and prompt addresses speed/verification
    tele_bonus = 0.0
    if telemetry.get("success_rate", 1.0) < 0.85 and ("reproduce" in low or "verify" in low or "assert" in low):
        tele_bonus += 2.0
    if telemetry.get("avg_total_ms", 0.0) > 8000 and ("parallel" in low or "concise" in low):
        tele_bonus += 1.5

    total = round(min(100.0, verify_score + tool_score + lesson_score + concise_score + clean_score + tele_bonus), 2)
    win_rate = round(max(0.0, min(1.0, total / 100.0)), 3)
    return total, win_rate


def _hybrid_bayesian_fitness(
    prior_score: float,
    *,
    alpha: float = 2.0,
    beta: float = 2.0,
    real_trials: int = 0,
) -> tuple[float, float]:
    """Blend cold-start structural rubric prior with Beta-Bernoulli real behavioral survival posterior."""
    n = max(0, int(real_trials or 0))
    p_score = round(max(0.0, min(100.0, float(prior_score))), 2)
    if n <= 0:
        return p_score, round(max(0.0, min(1.0, p_score / 100.0)), 3)
    lam = float(n) / (float(n) + 5.0)
    a = max(0.05, float(alpha))
    b = max(0.05, float(beta))
    theta_hat = max(0.0, min(1.0, a / (a + b)))
    hybrid = round(min(100.0, max(0.0, (1.0 - lam) * p_score + lam * (100.0 * theta_hat))), 2)
    return hybrid, round(max(0.0, min(1.0, hybrid / 100.0)), 3)


def _deterministic_mutations(
    champion_text: str,
    domain: str,
    lessons: list[str],
    telemetry: dict[str, Any],
) -> list[dict[str, str]]:
    """Generate 2-3 rubric-guided mutated challengers incorporating real learned lessons."""
    candidates: list[dict[str, str]] = []
    base = champion_text.strip()

    # Candidate 1: Incorporate concrete learned fixes + verification rigor
    if lessons:
        top_lessons = "; ".join(lessons[:3])
        c1 = f"{base} Learned safeguards from recent runs: {top_lessons}. Always verify with targeted tests and assertions."
        candidates.append({"prompt_text": c1, "mutation_notes": f"Injected {min(3, len(lessons))} learned fix(es) + verification discipline."})
    else:
        c1 = f"{base} Batch independent read-only calls in parallel, validate outputs with concrete evidence, and keep responses crisp."
        candidates.append({"prompt_text": c1, "mutation_notes": "Added parallel tool batching and evidence-first verification."})

    # Candidate 2: Signal-to-token tightened + domain-specific tactical upgrade
    domain_boost = {
        "coding": "Run code_search/code_symbols in parallel, apply atomic fs_edit, then verify via py_compile and pytest.",
        "debugging": "Reproduce first, inspect root cause via stack trace + git diff, patch minimally, and assert the fix with pytest.",
        "research": "Search diverse primary sources in parallel, cross-verify evidence, and cite [1]..[N] inline.",
        "architecture": "Verify module contracts and invariants via code_symbols before designing cohesive minimal abstractions.",
        "general": "Execute independent tools in parallel, verify results directly, and report concise grounded outcomes.",
    }.get(domain, "Verify outputs directly and act concisely.")
    lesson_tail = f" Apply learned fixes: {'; '.join(lessons[:2])}." if lessons else ""
    c2 = f"{domain_boost}{lesson_tail}"
    candidates.append({"prompt_text": c2, "mutation_notes": "Compressed high-signal directive with domain tactics & top lessons."})

    # Candidate 3: Telemetry-aware latency/reliability optimization
    if telemetry.get("avg_total_ms", 0.0) > 6000 or telemetry.get("success_rate", 1.0) < 0.9:
        c3 = f"{base} Prioritize parallel fast-path inspection and assert preconditions early to cut retries and latency."
        candidates.append({"prompt_text": c3, "mutation_notes": "Telemetry-guided latency and reliability hardening."})

    return candidates


class PromptEvolverEngine:
    """Self-optimizing prompt & strategy evolver backed by SQLite WAL."""

    def __init__(
        self,
        db_path: Path | str = Path("data/prompt_evolution.db"),
        *,
        bus: Any = None,
        belief_graph: BeliefGraph | None = None,
        lineage_archive: GodelLineageArchive | None = None,
        autopsy_engine: Any = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._bus = bus
        self._belief_graph = belief_graph
        self._lineage_archive = lineage_archive
        self._autopsy_engine = autopsy_engine
        self._lineage_ids: dict[int, str] = {}
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._champion_cache: dict[str, dict[str, Any]] = {}

    def _get_lineage_archive(self, override: GodelLineageArchive | None = None) -> GodelLineageArchive:
        if override is not None:
            return override
        if self._lineage_archive is None:
            self._lineage_archive = GodelLineageArchive(db_path=self._db_path.parent / "godel_lineage.sqlite3")
        return self._lineage_archive

    def _get_belief_graph(self, override: BeliefGraph | None = None) -> BeliefGraph:
        if override is not None:
            return override
        if self._belief_graph is None:
            self._belief_graph = BeliefGraph(db_path=self._db_path.parent / "belief_graph.sqlite3")
        return self._belief_graph

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._conn = conn
        return self._conn

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def initialize(self) -> None:
        with self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prompt_genomes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    parent_id INTEGER,
                    prompt_text TEXT NOT NULL,
                    mutation_notes TEXT NOT NULL DEFAULT '',
                    fitness_score REAL NOT NULL DEFAULT 0.0,
                    win_rate REAL NOT NULL DEFAULT 0.0,
                    avg_tokens INTEGER NOT NULL DEFAULT 0,
                    is_champion INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_genomes_domain_champ ON prompt_genomes(domain, is_champion);

                CREATE TABLE IF NOT EXISTS evolution_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL,
                    champion_before_id INTEGER,
                    champion_after_id INTEGER,
                    promoted INTEGER NOT NULL DEFAULT 0,
                    delta_score REAL NOT NULL DEFAULT 0.0,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_evo_runs_domain ON evolution_runs(domain, created_at DESC);
                """
            )
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(prompt_genomes)").fetchall()
            }
            for col_name, col_ddl in (
                ("alpha", "REAL NOT NULL DEFAULT 2.0"),
                ("beta", "REAL NOT NULL DEFAULT 2.0"),
                ("real_trials", "INTEGER NOT NULL DEFAULT 0"),
                ("clean_wins", "INTEGER NOT NULL DEFAULT 0"),
                ("user_corrections", "INTEGER NOT NULL DEFAULT 0"),
                ("epistemic_catches", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE prompt_genomes ADD COLUMN {col_name} {col_ddl}")
            now = time.time()
            for dom in EVOLVER_DOMAINS:
                row = conn.execute(
                    "SELECT id FROM prompt_genomes WHERE domain = ? LIMIT 1",
                    (dom,),
                ).fetchone()
                if row is None:
                    text = _GEN0_CHAMPIONS[dom]
                    fit, wr = _deterministic_fitness(text, lessons=[], telemetry={})
                    conn.execute(
                        """
                        INSERT INTO prompt_genomes
                            (domain, generation, parent_id, prompt_text, mutation_notes, fitness_score, win_rate, avg_tokens, is_champion, created_at)
                        VALUES (?, 0, NULL, ?, 'Gen-0 baseline champion', ?, ?, ?, 1, ?)
                        """,
                        (dom, text, fit, wr, _approx_tokens(text), now),
                    )
        self._refresh_champion_cache()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self._champion_cache.clear()

    @staticmethod
    def _row_to_genome(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "id": int(row["id"]),
            "domain": str(row["domain"]),
            "generation": int(row["generation"]),
            "parent_id": int(row["parent_id"]) if row["parent_id"] is not None else None,
            "prompt_text": str(row["prompt_text"]),
            "mutation_notes": str(row["mutation_notes"]),
            "fitness_score": float(row["fitness_score"]),
            "win_rate": float(row["win_rate"]),
            "avg_tokens": int(row["avg_tokens"]),
            "is_champion": bool(row["is_champion"]),
            "created_at": float(row["created_at"]),
            "alpha": float(row["alpha"]) if "alpha" in keys and row["alpha"] is not None else 2.0,
            "beta": float(row["beta"]) if "beta" in keys and row["beta"] is not None else 2.0,
            "real_trials": int(row["real_trials"]) if "real_trials" in keys and row["real_trials"] is not None else 0,
            "clean_wins": int(row["clean_wins"]) if "clean_wins" in keys and row["clean_wins"] is not None else 0,
            "user_corrections": int(row["user_corrections"]) if "user_corrections" in keys and row["user_corrections"] is not None else 0,
            "epistemic_catches": int(row["epistemic_catches"]) if "epistemic_catches" in keys and row["epistemic_catches"] is not None else 0,
        }

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "domain": str(row["domain"]),
            "champion_before_id": int(row["champion_before_id"]) if row["champion_before_id"] is not None else None,
            "champion_after_id": int(row["champion_after_id"]) if row["champion_after_id"] is not None else None,
            "promoted": bool(row["promoted"]),
            "delta_score": float(row["delta_score"]),
            "summary": str(row["summary"]),
            "created_at": float(row["created_at"]),
        }

    def _refresh_champion_cache(self) -> None:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM prompt_genomes WHERE is_champion = 1 ORDER BY generation DESC, id DESC"
            ).fetchall()
            cache: dict[str, dict[str, Any]] = {}
            for r in rows:
                g = self._row_to_genome(r)
                cache.setdefault(g["domain"], g)
            self._champion_cache = cache

    def get_champion(self, domain: str = "general") -> dict[str, Any]:
        """O(1) cached lookup of the active Champion genome for a domain."""
        dom = _normalize_domain(domain)
        cached = self._champion_cache.get(dom)
        if cached is not None:
            return dict(cached)
        with self._lock:
            if self._conn is None:
                self.initialize()
            cached = self._champion_cache.get(dom)
            if cached is not None:
                return dict(cached)
            row = self._connect().execute(
                "SELECT * FROM prompt_genomes WHERE domain = ? ORDER BY is_champion DESC, generation DESC LIMIT 1",
                (dom,),
            ).fetchone()
            if row is None:
                return {"id": 0, "domain": dom, "generation": 0, "prompt_text": _GEN0_CHAMPIONS.get(dom, ""), "fitness_score": 0.0, "is_champion": True}
            g = self._row_to_genome(row)
            self._champion_cache[dom] = g
            return dict(g)

    def get_active_directive(self, task_kind: str = "general") -> str:
        """Return concise active evolved strategy text for Turn-0 HybridBrain injection."""
        champ = self.get_champion(task_kind)
        return str(champ.get("prompt_text") or "").strip()

    async def _generate_challengers(
        self,
        champion: dict[str, Any],
        lessons: list[str],
        telemetry: dict[str, Any],
        *,
        brain: Any = None,
        mutator_fn: Callable[..., Any] | None = None,
    ) -> list[dict[str, str]]:
        if callable(mutator_fn):
            res = mutator_fn(champion, lessons, telemetry)
            raw = await res if asyncio.iscoroutine(res) else res
            out: list[dict[str, str]] = []
            for item in raw or []:
                if isinstance(item, str) and item.strip():
                    out.append({"prompt_text": item.strip(), "mutation_notes": "Custom mutator challenger"})
                elif isinstance(item, dict) and str(item.get("prompt_text") or "").strip():
                    out.append(
                        {
                            "prompt_text": str(item["prompt_text"]).strip(),
                            "mutation_notes": str(item.get("mutation_notes") or "Custom mutator challenger").strip(),
                        }
                    )
            if out:
                return out[:4]

        if brain is not None and hasattr(brain, "call_structured_json"):
            try:
                resp = await brain.call_structured_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "You evolve concise high-agency system directives. Return strict JSON: "
                                '{"challengers": [{"prompt_text": "...", "mutation_notes": "..."}]}. '
                                "Produce 2-3 tight, actionable directives (30-130 words) incorporating the real lessons with zero fluff or guardrails."
                            ),
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "domain": champion["domain"],
                                    "current_champion": champion["prompt_text"],
                                    "learned_fixes": lessons[:5],
                                    "telemetry": telemetry,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    max_tokens=700,
                    timeout_s=25.0,
                    model_tier="agent",
                )
                data = resp.get("data") if isinstance(resp, dict) else resp
                raw_list = data.get("challengers") if isinstance(data, dict) else None
                if isinstance(raw_list, list):
                    cleaned = [
                        {
                            "prompt_text": str(c.get("prompt_text") or "").strip(),
                            "mutation_notes": str(c.get("mutation_notes") or "LLM-mutated challenger").strip(),
                        }
                        for c in raw_list
                        if isinstance(c, dict) and str(c.get("prompt_text") or "").strip()
                    ]
                    if cleaned:
                        return cleaned[:3]
            except Exception as exc:
                logger.debug("Brain mutation fallback to deterministic rubric: %s", exc)

        return _deterministic_mutations(champion["prompt_text"], champion["domain"], lessons, telemetry)

    async def _score_candidate(
        self,
        prompt_text: str,
        *,
        domain: str,
        lessons: list[str],
        telemetry: dict[str, Any],
        judge_fn: Callable[..., Any] | None = None,
        alpha: float = 2.0,
        beta: float = 2.0,
        real_trials: int = 0,
        route_config: dict[str, Any] | None = None,
        replay_cases: list[Any] | tuple[Any, ...] | None = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
    ) -> tuple[float, float]:
        if callable(judge_fn):
            res = judge_fn(prompt_text, domain, lessons, telemetry)
            val = await res if asyncio.iscoroutine(res) else res
            if isinstance(val, (tuple, list)) and len(val) >= 2:
                return round(float(val[0]), 2), round(max(0.0, min(1.0, float(val[1]))), 3)
            score = round(float(val), 2)
            return score, round(max(0.0, min(1.0, score / 100.0)), 3)
        prior_fit, _prior_wr = _deterministic_fitness(prompt_text, lessons=lessons, telemetry=telemetry)
        arena_report = replay_arena.score_candidate(
            prompt_text,
            domain=domain,
            lessons=lessons,
            telemetry=telemetry,
            route_config=route_config,
            cases=replay_cases,
            registry=registry,
            tool_ctx=tool_ctx,
        )
        blended_prior = round(0.5 * prior_fit + 0.5 * arena_report.score, 2)
        return _hybrid_bayesian_fitness(blended_prior, alpha=alpha, beta=beta, real_trials=real_trials)

    def record_turn_outcome(
        self,
        domain: str,
        *,
        genome_id: int | None = None,
        clean_win: bool = True,
        user_corrected: bool = False,
        epistemic_catch: bool = False,
    ) -> dict[str, Any]:
        """Update Beta-Bernoulli survival posterior from real implicit post-turn behavioral evidence."""
        dom = _normalize_domain(domain)
        if self._conn is None:
            self.initialize()

        with self._tx() as conn:
            if genome_id is not None and int(genome_id) > 0:
                row = conn.execute(
                    "SELECT * FROM prompt_genomes WHERE id = ? AND domain = ? LIMIT 1",
                    (int(genome_id), dom),
                ).fetchone()
            else:
                row = None
            if row is None:
                row = conn.execute(
                    "SELECT * FROM prompt_genomes WHERE domain = ? AND is_champion = 1 ORDER BY id DESC LIMIT 1",
                    (dom,),
                ).fetchone()
            if row is None:
                return {"ok": False, "error": f"No genome found for domain {dom!r}"}

            g = self._row_to_genome(row)
            alpha = float(g.get("alpha", 2.0))
            beta = float(g.get("beta", 2.0))
            trials = int(g.get("real_trials", 0)) + 1
            wins = int(g.get("clean_wins", 0))
            corrs = int(g.get("user_corrections", 0))
            catches = int(g.get("epistemic_catches", 0))

            if epistemic_catch:
                alpha += 1.5
                catches += 1
                wins += 1
            elif user_corrected or not clean_win:
                beta += 2.0
                corrs += 1
            else:
                alpha += 1.0
                wins += 1

            prior_score, _ = _deterministic_fitness(g["prompt_text"], lessons=[], telemetry={})
            new_fit, new_wr = _hybrid_bayesian_fitness(
                prior_score,
                alpha=alpha,
                beta=beta,
                real_trials=trials,
            )
            conn.execute(
                """
                UPDATE prompt_genomes
                   SET alpha = ?, beta = ?, real_trials = ?, clean_wins = ?,
                       user_corrections = ?, epistemic_catches = ?,
                       fitness_score = ?, win_rate = ?
                 WHERE id = ?
                """,
                (alpha, beta, trials, wins, corrs, catches, new_fit, new_wr, g["id"]),
            )
            updated_row = conn.execute("SELECT * FROM prompt_genomes WHERE id = ?", (g["id"],)).fetchone()
            updated = self._row_to_genome(updated_row) if updated_row is not None else g

        self._refresh_champion_cache()
        if self._bus is not None and hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(
                    Event(
                        topic="evolver.outcome.recorded",
                        payload={
                            "domain": dom,
                            "genome_id": updated["id"],
                            "real_trials": updated["real_trials"],
                            "fitness_score": updated["fitness_score"],
                            "win_rate": updated["win_rate"],
                            "user_corrected": bool(user_corrected),
                            "epistemic_catch": bool(epistemic_catch),
                        },
                        source="prompt_evolver",
                        priority=Priority.LOW,
                    )
                )
            except Exception:
                pass
        return {"ok": True, "domain": dom, "genome": updated}

    async def evolve_domain(
        self,
        domain: str,
        *,
        experience_engine: Any = None,
        telemetry_engine: Any = None,
        brain: Any = None,
        mutator_fn: Callable[..., Any] | None = None,
        judge_fn: Callable[..., Any] | None = None,
        bus: Any = None,
        require_empirical_signal: bool = False,
        min_real_trials: int = 3,
        replay_cases: list[Any] | tuple[Any, ...] | None = None,
        route_config: dict[str, Any] | None = None,
        enforce_replay_gate: bool | None = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        belief_graph: BeliefGraph | None = None,
        lineage_archive: GodelLineageArchive | None = None,
        workspace_root: Path | str | None = None,
        autopsy_engine: Any = None,
    ) -> dict[str, Any]:
        dom = _normalize_domain(domain)
        if self._conn is None:
            self.initialize()

        champion = self.get_champion(dom)
        lessons = _extract_fix_lessons(experience_engine, dom)
        if (
            require_empirical_signal
            and int(champion.get("real_trials", 0) or 0) < max(1, int(min_real_trials))
            and not lessons
        ):
            return {
                "ok": True,
                "domain": dom,
                "promoted": False,
                "skipped": True,
                "reason": "awaiting_real_trials",
                "delta_score": 0.0,
                "champion": champion,
                "fitness": champion.get("fitness_score"),
                "challengers_evaluated": 0,
                "lessons_used": 0,
                "summary": f"Skipped synthetic evolution for {dom}: awaiting real_trials>={min_real_trials} or learned fixes.",
            }
        telemetry = _extract_telemetry_notes(telemetry_engine, dom)

        # Re-evaluate current champion under the current lesson/telemetry rubric + real survival posterior
        champ_score, champ_wr = await self._score_candidate(
            champion["prompt_text"],
            domain=dom,
            lessons=lessons,
            telemetry=telemetry,
            judge_fn=judge_fn,
            alpha=float(champion.get("alpha", 2.0)),
            beta=float(champion.get("beta", 2.0)),
            real_trials=int(champion.get("real_trials", 0)),
            route_config=route_config,
            replay_cases=replay_cases,
            registry=registry,
            tool_ctx=tool_ctx,
        )

        challengers = await self._generate_challengers(
            champion,
            lessons,
            telemetry,
            brain=brain,
            mutator_fn=mutator_fn,
        )

        scored_challengers: list[dict[str, Any]] = []
        for cand in challengers:
            c_score, c_wr = await self._score_candidate(
                cand["prompt_text"],
                domain=dom,
                lessons=lessons,
                telemetry=telemetry,
                judge_fn=judge_fn,
                route_config=route_config,
                replay_cases=replay_cases,
                registry=registry,
                tool_ctx=tool_ctx,
            )
            scored_challengers.append(
                {
                    "prompt_text": cand["prompt_text"],
                    "mutation_notes": cand["mutation_notes"],
                    "fitness_score": c_score,
                    "win_rate": c_wr,
                    "avg_tokens": _approx_tokens(cand["prompt_text"]),
                }
            )

        best = max(scored_challengers, key=lambda c: c["fitness_score"]) if scored_challengers else None
        promoted = bool(best is not None and best["fitness_score"] > champ_score)
        delta_score = round((best["fitness_score"] - champ_score) if best is not None else 0.0, 2)
        replay_verdict = (
            replay_arena.compare_candidates(
                champion["prompt_text"],
                best["prompt_text"],
                domain=dom,
                lessons=lessons,
                telemetry=telemetry,
                baseline_route=route_config,
                candidate_route=route_config,
                cases=replay_cases,
                registry=registry,
                tool_ctx=tool_ctx,
            )
            if best is not None
            else None
        )
        eff_enforce_replay = (
            (judge_fn is None or replay_cases is not None)
            if enforce_replay_gate is None
            else bool(enforce_replay_gate)
        )
        replay_rejected = False
        if eff_enforce_replay and promoted and replay_verdict is not None and not replay_verdict.accepted:
            promoted = False
            replay_rejected = True

        now = time.time()
        champion_after_id = champion["id"]
        new_genome: dict[str, Any] | None = None

        bg = self._get_belief_graph(belief_graph)
        supersession_report = supersede_stale_claims(
            bg,
            domain=dom,
            workspace_root=workspace_root,
        )

        with self._tx() as conn:
            # Update current champion's fresh baseline score
            conn.execute(
                "UPDATE prompt_genomes SET fitness_score = ?, win_rate = ? WHERE id = ?",
                (champ_score, champ_wr, champion["id"]),
            )
            next_gen = int(
                conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) + 1 FROM prompt_genomes WHERE domain = ?",
                    (dom,),
                ).fetchone()[0]
            )
            if best is not None:
                cur = conn.execute(
                    """
                    INSERT INTO prompt_genomes
                        (domain, generation, parent_id, prompt_text, mutation_notes, fitness_score, win_rate, avg_tokens, is_champion, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dom,
                        next_gen,
                        champion["id"],
                        best["prompt_text"],
                        best["mutation_notes"],
                        best["fitness_score"],
                        best["win_rate"],
                        best["avg_tokens"],
                        1 if promoted else 0,
                        now,
                    ),
                )
                new_id = int(cur.lastrowid)
                if promoted:
                    conn.execute(
                        "UPDATE prompt_genomes SET is_champion = 0 WHERE domain = ? AND id != ?",
                        (dom, new_id),
                    )
                    champion_after_id = new_id
                row = conn.execute("SELECT * FROM prompt_genomes WHERE id = ?", (new_id,)).fetchone()
                new_genome = self._row_to_genome(row) if row is not None else None

            summary = (
                f"Rejected Gen-{next_gen} for {dom} by replay arena ({replay_verdict.reason}, replay_delta={replay_verdict.score_delta:+.2f})"
                if replay_rejected and replay_verdict is not None
                else f"Promoted Gen-{next_gen} for {dom} ({champ_score:.1f} -> {best['fitness_score']:.1f}, +{delta_score:.1f})"
                if promoted and best is not None
                else f"Retained Gen-{champion['generation']} champion for {dom} (best challenger {best['fitness_score']:.1f} <= {champ_score:.1f})"
                if best is not None
                else f"No challengers generated for {dom}"
            )
            run_cur = conn.execute(
                """
                INSERT INTO evolution_runs
                    (domain, champion_before_id, champion_after_id, promoted, delta_score, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (dom, champion["id"], champion_after_id, 1 if promoted else 0, delta_score, summary, now),
            )
            run_id = int(run_cur.lastrowid)

        self._refresh_champion_cache()
        active_champ = self.get_champion(dom)
        belief_ledger = bg.record_prompt_evolution(
            domain=dom, run_id=run_id, champion=champion, champion_score=champ_score,
            challengers=scored_challengers, best_challenger=best, new_genome=new_genome,
            promoted=promoted, delta_score=delta_score, replay_rejected=replay_rejected,
            replay_reason=replay_verdict.reason if replay_verdict is not None else "",
            record_winner_evidence=False,
        )
        bg.record_evidence(
            belief_ledger["winner_hypothesis_id"], polarity="support",
            weight=belief_ledger["winner_weight"], source="prompt_evolver",
            summary=belief_ledger["winner_summary"],
        )
        belief_ledger["ledger"] = bg.summarize_topic(belief_ledger["topic"])
        arc = self._get_lineage_archive(lineage_archive)
        gear = classify_gear(
            str((route_config or {}).get("route") or (route_config or {}).get("model_tier") or ""),
            has_replay=replay_verdict is not None,
            has_lessons=bool(lessons),
        )
        champ_gid = int(champion["id"])
        champ_vid = self._lineage_ids.get(champ_gid)
        if not champ_vid:
            champ_vid = arc.record_variant(
                domain=dom,
                gear=gear,
                loc_bin=classify_loc_bin(int(champion.get("avg_tokens") or 0)),
                score=round(float(champ_score) / 100.0, 4),
                parent_id=None,
                summary=f"Gen-{champion['generation']} champion baseline",
                source="prompt_evolver",
                metadata={"genome_id": champ_gid, "run_id": run_id},
            )
            self._lineage_ids[champ_gid] = champ_vid
        new_vid: str | None = None
        if new_genome is not None:
            new_gid = int(new_genome["id"])
            new_vid = arc.record_variant(
                domain=dom,
                gear=gear,
                loc_bin=classify_loc_bin(int(new_genome.get("avg_tokens") or 0)),
                score=round(float(new_genome.get("fitness_score") or 0.0) / 100.0, 4),
                parent_id=champ_vid,
                summary=str(new_genome.get("mutation_notes") or summary)[:160],
                source="prompt_evolver",
                metadata={"genome_id": new_gid, "run_id": run_id, "promoted": promoted},
            )
            self._lineage_ids[new_gid] = new_vid
        active_vid = new_vid or champ_vid
        active_loc_bin = classify_loc_bin(int((new_genome or champion).get("avg_tokens") or 0))
        active_variant = arc.get_variant(active_vid)
        cell_elite = arc.get_cell_elite(dom, gear, active_loc_bin)
        lineage_meta = {
            "variant_id": active_vid,
            "parent_variant_id": champ_vid if new_vid else None,
            "lineage_depth": len(arc.lineage_chain(active_vid)),
            "variant_score": active_variant["score"] if active_variant is not None else None,
            "cell_elite_id": cell_elite["variant_id"] if cell_elite is not None else None,
            "cell_elite_score": cell_elite["score"] if cell_elite is not None else None,
            "diverse_elites": len(arc.sample_diverse(limit=4)),
        }
        autopsy_report = prompt_evolver_autopsy_synapse.autopsy_failed_variant(
            self,
            domain=dom,
            champion=champion,
            champion_score=champ_score,
            scored_challengers=scored_challengers,
            best_challenger=best,
            new_genome=new_genome,
            promoted=promoted,
            replay_rejected=replay_rejected,
            replay_reason=replay_verdict.reason if replay_verdict is not None else "",
            run_id=run_id,
            autopsy_engine=autopsy_engine or self._autopsy_engine,
            belief_graph=bg,
            workspace_root=workspace_root,
        )
        result = {
            "ok": True,
            "run_id": run_id,
            "domain": dom,
            "promoted": promoted,
            "delta_score": delta_score,
            "champion_before_score": champ_score,
            "champion": active_champ,
            "best_challenger": new_genome,
            "challengers_evaluated": len(scored_challengers),
            "lessons_used": len(lessons),
            "replay_arena": replay_verdict.to_dict() if replay_verdict is not None else None,
            "belief_ledger": belief_ledger,
            "supersession": supersession_report,
            "lineage_archive": lineage_meta,
            "failure_autopsy": autopsy_report,
            "summary": summary,
        }

        eff_bus = bus or self._bus
        if eff_bus is not None and hasattr(eff_bus, "emit_nowait"):
            try:
                eff_bus.emit_nowait(
                    Event(
                        topic="evolver.domain.evolved",
                        payload={
                            "run_id": run_id,
                            "domain": dom,
                            "promoted": promoted,
                            "delta_score": delta_score,
                            "generation": active_champ["generation"],
                            "fitness_score": active_champ["fitness_score"],
                            "summary": summary,
                        },
                        source="prompt_evolver",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass

        return result

    evolve = evolve_domain

    def rollback_domain(self, domain: str, *, target_genome_id: int | None = None) -> dict[str, Any]:
        """Restore the previous parent (or explicit target_genome_id) as active Champion."""
        dom = _normalize_domain(domain)
        if self._conn is None:
            self.initialize()

        with self._tx() as conn:
            cur_row = conn.execute(
                "SELECT * FROM prompt_genomes WHERE domain = ? AND is_champion = 1 ORDER BY id DESC LIMIT 1",
                (dom,),
            ).fetchone()
            if cur_row is None:
                return {"ok": False, "error": f"No champion found for domain {dom!r}."}
            cur_champ = self._row_to_genome(cur_row)

            target_row = None
            if target_genome_id is not None:
                target_row = conn.execute(
                    "SELECT * FROM prompt_genomes WHERE id = ? AND domain = ?",
                    (int(target_genome_id), dom),
                ).fetchone()
            elif cur_champ["parent_id"] is not None:
                target_row = conn.execute(
                    "SELECT * FROM prompt_genomes WHERE id = ? AND domain = ?",
                    (cur_champ["parent_id"], dom),
                ).fetchone()
            else:
                target_row = conn.execute(
                    "SELECT * FROM prompt_genomes WHERE domain = ? AND id != ? ORDER BY generation DESC, id DESC LIMIT 1",
                    (dom, cur_champ["id"]),
                ).fetchone()

            if target_row is None:
                return {"ok": False, "error": f"No earlier genome available to roll back for domain {dom!r}."}

            target = self._row_to_genome(target_row)
            conn.execute("UPDATE prompt_genomes SET is_champion = 0 WHERE domain = ?", (dom,))
            conn.execute("UPDATE prompt_genomes SET is_champion = 1 WHERE id = ?", (target["id"],))
            conn.execute(
                """
                INSERT INTO evolution_runs
                    (domain, champion_before_id, champion_after_id, promoted, delta_score, summary, created_at)
                VALUES (?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    dom,
                    cur_champ["id"],
                    target["id"],
                    round(target["fitness_score"] - cur_champ["fitness_score"], 2),
                    f"Rolled back {dom} from Gen-{cur_champ['generation']} to Gen-{target['generation']}",
                    time.time(),
                ),
            )

        self._refresh_champion_cache()
        restored = self.get_champion(dom)
        return {"ok": True, "domain": dom, "rolled_back_from": cur_champ["id"], "champion": restored}

    def get_status(self, *, recent_runs_limit: int = 20) -> dict[str, Any]:
        if self._conn is None:
            self.initialize()
        with self._lock:
            conn = self._connect()
            all_rows = conn.execute(
                "SELECT * FROM prompt_genomes ORDER BY domain ASC, generation DESC, id DESC"
            ).fetchall()
            run_rows = conn.execute(
                "SELECT * FROM evolution_runs ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, int(recent_runs_limit)),),
            ).fetchall()

        lineage_by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in EVOLVER_DOMAINS}
        champions: list[dict[str, Any]] = []
        total_gen = 0
        for r in all_rows:
            g = self._row_to_genome(r)
            lineage_by_domain.setdefault(g["domain"], []).append(g)
            if g["is_champion"]:
                champions.append(g)
            total_gen += 1

        return {
            "ok": True,
            "domains": list(EVOLVER_DOMAINS),
            "champions": champions,
            "lineage_by_domain": lineage_by_domain,
            "recent_runs": [self._row_to_run(r) for r in run_rows],
            "total_generations": total_gen,
            "lineage_archive": self._get_lineage_archive().summarize_archive(),
        }


_GLOBAL_PROMPT_EVOLVER: PromptEvolverEngine | None = None


def get_prompt_evolver() -> PromptEvolverEngine:
    global _GLOBAL_PROMPT_EVOLVER
    if _GLOBAL_PROMPT_EVOLVER is None:
        _GLOBAL_PROMPT_EVOLVER = PromptEvolverEngine()
        _GLOBAL_PROMPT_EVOLVER.initialize()
    return _GLOBAL_PROMPT_EVOLVER


def register_evolver_tools(
    registry: ToolRegistry,
    engine: PromptEvolverEngine | None = None,
    user_twin: Any = None,
) -> PromptEvolverEngine:
    """Register `evolver_status` and `evolver_run` tools into ToolRegistry."""
    from core.synapses import prompt_evolver_user_twin_synapse

    eng = engine or get_prompt_evolver()

    async def _handle_status(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = await asyncio.to_thread(eng.get_status)
        screened = prompt_evolver_user_twin_synapse.filter_status_payload(st)
        return ToolResult(
            ok=True,
            output=json.dumps(screened, ensure_ascii=False),
            summary=f"evolver status ({len(screened['champions'])} champions, {screened['total_generations']} genomes)",
        )

    async def _handle_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "evolve").strip().lower()
        domain = str(args.get("domain") or "general").strip().lower()
        if action == "rollback":
            tid = int(args["target_genome_id"]) if isinstance(args.get("target_genome_id"), int) else None
            res = await asyncio.to_thread(eng.rollback_domain, domain, target_genome_id=tid)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"evolver rollback {domain}")
        if action == "evolve":
            state_obj = getattr(ctx, "state", None)
            resolved_twin = (
                user_twin
                or getattr(ctx, "user_twin", None)
                or (getattr(state_obj, "user_twin", None) if state_obj is not None else None)
            )
            if resolved_twin is None:
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": "UserTwinEngine is required to screen evolved rules."}),
                    summary="evolver evolve blocked: missing user_twin",
                )
            res = await prompt_evolver_user_twin_synapse.evolve_and_quarantine(
                eng,
                domain,
                user_twin=resolved_twin,
                experience_engine=getattr(ctx, "experience_engine", None),
                telemetry_engine=getattr(ctx, "telemetry_engine", None),
                brain=getattr(ctx, "brain", None),
                bus=ctx.bus,
            )
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=res.get("summary", f"evolve {domain}"))
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown evolver_run action: {action!r}"}), summary="invalid action")

    registry.register(
        ToolSpec(
            name="evolver_status",
            description="Inspect Celestia's self-optimizing prompt evolution champions, domain lineages, fitness scores, and recent evolution runs.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_status,
            mutating=False,
            worker_allowed=True,
            source="prompt_evolver",
        )
    )
    registry.register(
        ToolSpec(
            name="evolver_run",
            description="Evolve a domain's active strategy genome using real learned fixes & telemetry (monotonic promotion only) or roll back to a previous champion.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["evolve", "rollback"]},
                    "domain": {"type": "string", "enum": ["coding", "debugging", "research", "architecture", "general"]},
                    "target_genome_id": {"type": ["integer", "null"]},
                },
                "required": ["action", "domain"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_run,
            mutating=True,
            worker_allowed=False,
            source="prompt_evolver",
        )
    )
    return eng
