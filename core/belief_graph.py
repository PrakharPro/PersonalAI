from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BELIEF_DB_PATH = PROJECT_ROOT / "data" / "belief_graph.sqlite3"
_DISPROVEN_THRESHOLD, _SUPPORTED_THRESHOLD, _LOG_ODDS_SCALE = 0.20, 0.75, 1.25


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _norm_topic(topic: str) -> str:
    return " ".join(str(topic or "").split()).strip()


def _prior_from_scores(scores: Any) -> float:
    if not isinstance(scores, Mapping):
        return 0.5
    vals: list[float] = []
    for key in ("correctness", "completeness", "elegance", "edge_cases"):
        raw = scores.get(key)
        if raw is not None:
            try:
                vals.append(_clamp(float(raw) / 100.0, 0.0, 1.0))
            except (TypeError, ValueError):
                continue
    return round(_clamp(0.25 + 0.50 * (sum(vals) / len(vals)), 0.25, 0.75), 4) if vals else 0.5


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    id: str
    hypothesis_id: str
    polarity: str
    weight: float
    summary: str
    source: str
    is_falsifier: bool
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "hypothesis_id": self.hypothesis_id, "polarity": self.polarity,
            "weight": round(self.weight, 4), "summary": self.summary, "source": self.source,
            "is_falsifier": self.is_falsifier, "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class Hypothesis:
    id: str
    topic: str
    statement: str
    title: str
    prior: float
    confidence: float
    support_weight: float
    refute_weight: float
    support_count: int
    refute_count: int
    status: str
    falsification_reason: str
    source_run_id: str
    metadata: dict[str, Any]
    created_at: float
    updated_at: float

    @property
    def net_evidence(self) -> float:
        return round(self.support_weight - self.refute_weight, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "topic": self.topic, "statement": self.statement, "title": self.title,
            "prior": round(self.prior, 4), "confidence": round(self.confidence, 4),
            "support_weight": round(self.support_weight, 4), "refute_weight": round(self.refute_weight, 4),
            "net_evidence": self.net_evidence, "support_count": self.support_count,
            "refute_count": self.refute_count, "status": self.status,
            "falsification_reason": self.falsification_reason, "source_run_id": self.source_run_id,
            "metadata": dict(self.metadata), "created_at": self.created_at, "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class HypothesisEdge:
    id: str
    source_id: str
    target_id: str
    relation: str
    weight: float
    metadata: dict[str, Any]
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "source_id": self.source_id, "target_id": self.target_id,
            "relation": self.relation, "weight": round(self.weight, 4),
            "metadata": dict(self.metadata), "created_at": self.created_at,
        }


class BeliefGraph:
    """SQLite-backed epistemic ledger tracking competing hypotheses, evidence, and falsification."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_BELIEF_DB_PATH,
        *,
        disproven_threshold: float = _DISPROVEN_THRESHOLD,
        supported_threshold: float = _SUPPORTED_THRESHOLD,
    ) -> None:
        self._db_path = Path(db_path)
        self._disproven_threshold = _clamp(disproven_threshold, 0.01, 0.49)
        self._supported_threshold = _clamp(supported_threshold, 0.51, 0.99)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS hypotheses (
                    id TEXT PRIMARY KEY, topic TEXT NOT NULL, statement TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '', prior REAL NOT NULL, confidence REAL NOT NULL,
                    support_weight REAL NOT NULL DEFAULT 0.0, refute_weight REAL NOT NULL DEFAULT 0.0,
                    support_count INTEGER NOT NULL DEFAULT 0, refute_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active', falsification_reason TEXT NOT NULL DEFAULT '',
                    source_run_id TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY, hypothesis_id TEXT NOT NULL,
                    polarity TEXT NOT NULL CHECK(polarity IN ('support', 'refute')),
                    weight REAL NOT NULL, summary TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
                    is_falsifier INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
                    FOREIGN KEY(hypothesis_id) REFERENCES hypotheses(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_hypotheses_topic ON hypotheses(topic);
                CREATE INDEX IF NOT EXISTS idx_evidence_hypothesis_id ON evidence(hypothesis_id);
                CREATE TABLE IF NOT EXISTS hypothesis_edges (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    FOREIGN KEY(source_id) REFERENCES hypotheses(id) ON DELETE CASCADE,
                    FOREIGN KEY(target_id) REFERENCES hypotheses(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_hyp_edges_source ON hypothesis_edges(source_id);
                CREATE INDEX IF NOT EXISTS idx_hyp_edges_target ON hypothesis_edges(target_id);
                """
            )

    @staticmethod
    def _row_to_hypothesis(row: sqlite3.Row) -> Hypothesis:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return Hypothesis(
            id=str(row["id"]), topic=str(row["topic"]), statement=str(row["statement"]),
            title=str(row["title"] or ""), prior=float(row["prior"]), confidence=float(row["confidence"]),
            support_weight=float(row["support_weight"]), refute_weight=float(row["refute_weight"]),
            support_count=int(row["support_count"]), refute_count=int(row["refute_count"]),
            status=str(row["status"]), falsification_reason=str(row["falsification_reason"] or ""),
            source_run_id=str(row["source_run_id"] or ""), metadata=meta,
            created_at=float(row["created_at"]), updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> EvidenceRecord:
        return EvidenceRecord(
            id=str(row["id"]), hypothesis_id=str(row["hypothesis_id"]), polarity=str(row["polarity"]),
            weight=float(row["weight"]), summary=str(row["summary"]), source=str(row["source"] or ""),
            is_falsifier=bool(row["is_falsifier"]), created_at=float(row["created_at"]),
        )

    @staticmethod
    def _row_to_edge(row: sqlite3.Row) -> HypothesisEdge:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return HypothesisEdge(
            id=str(row["id"]), source_id=str(row["source_id"]), target_id=str(row["target_id"]),
            relation=str(row["relation"]), weight=float(row["weight"]), metadata=meta,
            created_at=float(row["created_at"]),
        )

    def add_edge(
        self,
        source_id: str,
        target_id: str,
        *,
        relation: str,
        weight: float = 1.0,
        metadata: Mapping[str, Any] | None = None,
    ) -> HypothesisEdge:
        src = str(source_id or "").strip()
        dst = str(target_id or "").strip()
        rel = str(relation or "").strip()
        if not rel:
            raise ValueError("Edge relation must not be empty.")
        eff_weight = float(weight)
        if not math.isfinite(eff_weight) or eff_weight <= 0.0:
            raise ValueError(f"weight must be a positive finite number, got {weight!r}")
        eid, now = f"edge_{uuid.uuid4().hex[:8]}", time.time()
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False)
        with self._lock:
            if self.get_hypothesis(src) is None:
                raise KeyError(f"Source hypothesis not found: {src!r}")
            if self.get_hypothesis(dst) is None:
                raise KeyError(f"Target hypothesis not found: {dst!r}")
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO hypothesis_edges (id, source_id, target_id, relation, weight, metadata_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (eid, src, dst, rel, eff_weight, meta_json, now),
                )
        return HypothesisEdge(
            id=eid, source_id=src, target_id=dst, relation=rel,
            weight=eff_weight, metadata=dict(metadata or {}), created_at=now,
        )

    def list_edges(
        self,
        *,
        hypothesis_id: str | None = None,
        relation: str | None = None,
        limit: int = 100,
    ) -> list[HypothesisEdge]:
        clauses: list[str] = []
        params: list[Any] = []
        if hypothesis_id is not None and str(hypothesis_id).strip():
            hid = str(hypothesis_id).strip()
            clauses.append("(source_id = ? OR target_id = ?)")
            params.extend([hid, hid])
        if relation is not None and str(relation).strip():
            clauses.append("relation = ?")
            params.append(str(relation).strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM hypothesis_edges {where_sql} ORDER BY created_at ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_edge(r) for r in rows]

    def supersede_hypothesis(
        self,
        old_hypothesis_id: str,
        new_hypothesis_id: str,
        *,
        reason: str = "",
        source: str = "belief_graph",
        weight: float = 1.0,
    ) -> Hypothesis:
        old_id = str(old_hypothesis_id or "").strip()
        new_id = str(new_hypothesis_id or "").strip()
        if old_id == new_id:
            raise ValueError("A hypothesis cannot supersede itself.")
        clean_reason = str(reason or "").strip()
        now = time.time()
        with self._lock:
            old_hyp = self.get_hypothesis(old_id)
            if old_hyp is None:
                raise KeyError(f"Old hypothesis not found: {old_id!r}")
            if self.get_hypothesis(new_id) is None:
                raise KeyError(f"New hypothesis not found: {new_id!r}")
            self.add_edge(
                new_id, old_id, relation="supersedes", weight=weight,
                metadata={"reason": clean_reason, "source": str(source or "").strip()},
            )
            merged_meta = dict(old_hyp.metadata)
            merged_meta["superseded_by"] = new_id
            eff_reason = clean_reason or old_hyp.falsification_reason
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE hypotheses SET status = 'superseded', falsification_reason = ?, "
                    "metadata_json = ?, updated_at = ? WHERE id = ?",
                    (eff_reason, json.dumps(merged_meta, ensure_ascii=False), now, old_id),
                )
        updated = self.get_hypothesis(old_id)
        assert updated is not None
        return updated

    def get_hypothesis(self, hypothesis_id: str) -> Hypothesis | None:
        hid = str(hypothesis_id or "").strip()
        if not hid:
            return None
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM hypotheses WHERE id = ?", (hid,)).fetchone()
        return self._row_to_hypothesis(row) if row is not None else None

    def list_evidence(self, hypothesis_id: str) -> list[EvidenceRecord]:
        hid = str(hypothesis_id or "").strip()
        if not hid:
            return []
        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM evidence WHERE hypothesis_id = ? ORDER BY created_at ASC", (hid,)
            ).fetchall()
        return [self._row_to_evidence(r) for r in rows]

    def add_hypothesis(
        self,
        topic: str,
        statement: str,
        *,
        title: str = "",
        prior: float = 0.5,
        hypothesis_id: str | None = None,
        source_run_id: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> Hypothesis:
        clean_topic, clean_stmt = _norm_topic(topic), str(statement or "").strip()
        if not clean_topic:
            raise ValueError("Hypothesis topic must not be empty.")
        if not clean_stmt:
            raise ValueError("Hypothesis statement must not be empty.")
        eff_prior = round(_clamp(prior, 0.05, 0.95), 4)
        hid = str(hypothesis_id or "").strip() or f"hyp_{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self._lock, contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """INSERT INTO hypotheses (
                    id, topic, statement, title, prior, confidence, support_weight, refute_weight,
                    support_count, refute_count, status, falsification_reason, source_run_id,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0.0, 0.0, 0, 0, 'active', '', ?, ?, ?, ?)""",
                (hid, clean_topic, clean_stmt, str(title or "").strip(), eff_prior, eff_prior,
                 str(source_run_id or "").strip(), json.dumps(dict(metadata or {}), ensure_ascii=False), now, now),
            )
        created = self.get_hypothesis(hid)
        assert created is not None
        return created

    def record_evidence(
        self,
        hypothesis_id: str,
        *,
        polarity: str,
        summary: str,
        weight: float = 0.5,
        source: str = "",
        is_falsifier: bool = False,
    ) -> Hypothesis:
        pol = str(polarity or "").strip().lower()
        if pol not in ("support", "refute"):
            raise ValueError(f"polarity must be 'support' or 'refute', got {polarity!r}")
        eff_weight = float(weight)
        if not math.isfinite(eff_weight) or eff_weight <= 0.0:
            raise ValueError(f"weight must be a positive finite number, got {weight!r}")
        clean_summary = str(summary or "").strip()
        if not clean_summary:
            raise ValueError("Evidence summary must not be empty.")
        hid = str(hypothesis_id or "").strip()
        now, ev_id = time.time(), f"ev_{uuid.uuid4().hex[:8]}"

        with self._lock:
            hyp = self.get_hypothesis(hid)
            if hyp is None:
                raise KeyError(f"Hypothesis not found: {hid!r}")
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO evidence (id, hypothesis_id, polarity, weight, summary, source, is_falsifier, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (ev_id, hid, pol, eff_weight, clean_summary, str(source or "").strip(),
                     1 if (is_falsifier and pol == "refute") else 0, now),
                )
            ev_records = self.list_evidence(hid)
            sw = sum(e.weight for e in ev_records if e.polarity == "support")
            rw = sum(e.weight for e in ev_records if e.polarity == "refute")
            sc = sum(1 for e in ev_records if e.polarity == "support")
            rc = sum(1 for e in ev_records if e.polarity == "refute")
            refutes = [e for e in ev_records if e.polarity == "refute"]
            falsifiers = [e for e in refutes if e.is_falsifier]
            prior = _clamp(hyp.prior, 0.05, 0.95)
            net = sw - rw
            logit = _clamp(math.log(prior / (1.0 - prior)) + _LOG_ODDS_SCALE * net, -12.0, 12.0)
            conf = 1.0 / (1.0 + math.exp(-logit))
            if falsifiers:
                status, conf, reason = "disproven", min(conf, 0.10), falsifiers[-1].summary
            elif conf <= self._disproven_threshold and rc > 0 and rw > sw:
                status, reason = "disproven", refutes[-1].summary
            elif conf >= self._supported_threshold and net > 0.0:
                status, reason = "supported", ""
            else:
                status, reason = "active", ""
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE hypotheses SET confidence = ?, support_weight = ?, refute_weight = ?, "
                    "support_count = ?, refute_count = ?, status = ?, falsification_reason = ?, updated_at = ? WHERE id = ?",
                    (round(conf, 4), round(sw, 4), round(rw, 4), sc, rc, status, reason, now, hid),
                )
        updated = self.get_hypothesis(hid)
        assert updated is not None
        return updated

    def rank_hypotheses(
        self, topic: str | None = None, *, include_disproven: bool = True, limit: int = 20
    ) -> list[Hypothesis]:
        clauses: list[str] = []
        params: list[Any] = []
        if topic is not None and _norm_topic(topic):
            clauses.append("topic = ?")
            params.append(_norm_topic(topic))
        if not include_disproven:
            clauses.append("status NOT IN ('disproven', 'superseded')")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM hypotheses {where_sql} ORDER BY "
                "CASE WHEN status IN ('disproven', 'superseded') THEN 1 ELSE 0 END ASC, "
                "(support_weight - refute_weight) DESC, confidence DESC, updated_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_hypothesis(r) for r in rows]

    def summarize_topic(self, topic: str, *, limit: int = 20) -> dict[str, Any]:
        norm = _norm_topic(topic)
        ranked = self.rank_hypotheses(norm, include_disproven=True, limit=limit)
        return {
            "topic": norm, "total_hypotheses": len(ranked),
            "active_count": sum(1 for h in ranked if h.status == "active"),
            "supported_count": sum(1 for h in ranked if h.status == "supported"),
            "disproven_count": sum(1 for h in ranked if h.status == "disproven"),
            "superseded_count": sum(1 for h in ranked if h.status == "superseded"),
            "leading_hypothesis_id": ranked[0].id if ranked else None,
            "hypotheses": [h.to_dict() for h in ranked],
        }

    def record_prompt_evolution(
        self,
        *,
        domain: str,
        run_id: int,
        champion: Mapping[str, Any],
        champion_score: float,
        challengers: Sequence[Mapping[str, Any]],
        best_challenger: Mapping[str, Any] | None,
        new_genome: Mapping[str, Any] | None,
        promoted: bool,
        delta_score: float,
        replay_rejected: bool = False,
        replay_reason: str = "",
        record_winner_evidence: bool = True,
    ) -> dict[str, Any]:
        dom = str(domain or "general").strip().lower()
        topic = f"prompt_evolution:{dom}"
        champ_id_val = champion.get("id", 0)
        champ_hid = f"prompt_genome_{dom}_{champ_id_val}"
        champ_prior = _clamp(float(champion_score) / 100.0, 0.05, 0.95)
        if self.get_hypothesis(champ_hid) is None:
            self.add_hypothesis(
                topic=topic,
                statement=str(champion.get("prompt_text") or "").strip() or f"{dom} champion genome {champ_id_val}",
                title=f"{dom} Gen-{champion.get('generation', 0)} champion",
                prior=champ_prior,
                hypothesis_id=champ_hid,
                source_run_id=f"evo_run_{run_id}",
                metadata={"domain": dom, "genome_id": champ_id_val, "generation": champion.get("generation", 0)},
            )

        challenger_hids: list[str] = []
        best_hid = ""
        edges_recorded = 0
        for idx, cand in enumerate(challengers):
            is_best = best_challenger is not None and cand is best_challenger
            if is_best and new_genome is not None and new_genome.get("id") is not None:
                cand_hid = f"prompt_genome_{dom}_{new_genome['id']}"
                cand_gen = new_genome.get("generation", int(champion.get("generation", 0)) + 1)
                cand_title = f"{dom} Gen-{cand_gen} challenger"
                cand_meta: dict[str, Any] = {
                    "domain": dom, "genome_id": new_genome["id"], "generation": cand_gen,
                    "fitness_score": float(cand.get("fitness_score", 0.0)),
                }
            else:
                cand_hid = f"prompt_cand_{dom}_run{run_id}_{idx}"
                cand_title = f"{dom} run-{run_id} challenger #{idx + 1}"
                cand_meta = {
                    "domain": dom, "run_id": run_id, "candidate_index": idx,
                    "fitness_score": float(cand.get("fitness_score", 0.0)),
                }
            cand_score = float(cand.get("fitness_score", 0.0))
            if self.get_hypothesis(cand_hid) is None:
                self.add_hypothesis(
                    topic=topic,
                    statement=str(cand.get("prompt_text") or "").strip() or cand_title,
                    title=cand_title,
                    prior=_clamp(cand_score / 100.0, 0.05, 0.95),
                    hypothesis_id=cand_hid,
                    source_run_id=f"evo_run_{run_id}",
                    metadata=cand_meta,
                )
            challenger_hids.append(cand_hid)
            if is_best:
                best_hid = cand_hid
            self.add_edge(
                cand_hid, champ_hid, relation="mutated_from", weight=1.0,
                metadata={"run_id": run_id, "mutation_notes": str(cand.get("mutation_notes") or "")},
            )
            delta_w = _clamp(0.5 + abs(cand_score - float(champion_score)) / 50.0, 0.25, 2.5)
            self.add_edge(
                cand_hid, champ_hid, relation="competes_with", weight=delta_w,
                metadata={"run_id": run_id, "score_delta": round(cand_score - float(champion_score), 2)},
            )
            edges_recorded += 2

        winner_hid = best_hid if (promoted and best_hid) else champ_hid
        winner_weight = round(_clamp(0.8 + abs(float(delta_score)) / 40.0, 0.5, 2.0), 4)
        if promoted and best_hid:
            winner_summary = f"Promoted in evolution run {run_id} for {dom} (delta {float(delta_score):+.2f})."
        elif replay_rejected:
            winner_summary = f"Retained champion in run {run_id} for {dom}; best challenger rejected by replay arena ({replay_reason or 'rejected'})."
        else:
            winner_summary = f"Retained champion in evolution run {run_id} for {dom} (best delta {float(delta_score):+.2f})."

        if record_winner_evidence:
            self.record_evidence(
                winner_hid, polarity="support", weight=winner_weight,
                source="prompt_evolver", summary=winner_summary,
            )

        superseded_ids: list[str] = []
        if promoted and best_hid:
            reason = f"Superseded by higher-fitness challenger in run {run_id} (delta {float(delta_score):+.2f})."
            self.record_evidence(
                champ_hid, polarity="refute", weight=1.2, source="prompt_evolver",
                is_falsifier=True, summary=reason,
            )
            self.supersede_hypothesis(champ_hid, winner_hid, reason=reason, source="prompt_evolver")
            superseded_ids.append(champ_hid)
            edges_recorded += 1
            for idx, cand_hid in enumerate(challenger_hids):
                if cand_hid == winner_hid:
                    continue
                c_score = float(challengers[idx].get("fitness_score", 0.0))
                l_reason = f"Outscored by promoted winner in run {run_id} (score {c_score:.1f})."
                self.record_evidence(
                    cand_hid, polarity="refute", weight=1.0, source="prompt_evolver",
                    is_falsifier=True, summary=l_reason,
                )
                self.supersede_hypothesis(cand_hid, winner_hid, reason=l_reason, source="prompt_evolver")
                superseded_ids.append(cand_hid)
                edges_recorded += 1
        else:
            for idx, cand_hid in enumerate(challenger_hids):
                c_score = float(challengers[idx].get("fitness_score", 0.0))
                is_best_cand = best_hid == cand_hid
                if is_best_cand and replay_rejected:
                    l_reason = f"Rejected by replay arena in run {run_id}: {replay_reason or 'failed replay gate'}."
                else:
                    l_reason = f"Failed to beat champion in run {run_id} ({c_score:.1f} <= {float(champion_score):.1f})."
                self.record_evidence(
                    cand_hid, polarity="refute", weight=1.0, source="prompt_evolver",
                    is_falsifier=True, summary=l_reason,
                )
                self.supersede_hypothesis(cand_hid, champ_hid, reason=l_reason, source="prompt_evolver")
                superseded_ids.append(cand_hid)
                edges_recorded += 1

        return {
            "topic": topic,
            "champion_hypothesis_id": champ_hid,
            "winner_hypothesis_id": winner_hid,
            "winner_weight": winner_weight,
            "winner_summary": winner_summary,
            "challenger_hypothesis_ids": challenger_hids,
            "superseded_ids": superseded_ids,
            "edges_recorded": edges_recorded,
            "edges": [e.to_dict() for e in self.list_edges(hypothesis_id=winner_hid)],
            "ledger": self.summarize_topic(topic),
        }

    def record_reasoning_run(
        self, problem: str, nodes: Sequence[Mapping[str, Any]], *, winner_id: str, run_id: str = ""
    ) -> dict[str, Any]:
        clean_problem = _norm_topic(problem)
        for node in nodes:
            nid = str(node.get("id") or "")
            title = str(node.get("title") or nid).strip()
            proposal = str(node.get("proposal") or "").strip()
            ver_ok = node.get("verification_ok")
            ver_out = str(node.get("verification_output") or "").strip()[:240]
            hyp = self.add_hypothesis(
                topic=clean_problem, statement=proposal or title, title=title,
                prior=_prior_from_scores(node.get("scores")), source_run_id=run_id,
                metadata={"node_id": nid, "strategy": str(node.get("strategy") or ""),
                          "depth": int(node.get("depth") or 1), "score": float(node.get("score") or 0.0)},
            )
            if ver_ok is True:
                self.record_evidence(hyp.id, polarity="support", weight=1.2, source="python_probe",
                                     summary=ver_out or "Python verification probe passed.")
            elif ver_ok is False:
                self.record_evidence(hyp.id, polarity="refute", weight=1.5, source="python_probe",
                                     is_falsifier=True, summary=ver_out or "Python verification probe failed.")
            if bool(node.get("pruned", False)) and ver_ok is not False:
                self.record_evidence(hyp.id, polarity="refute", weight=0.6, source="branch_pruning",
                                     summary=f"Pruned during Tree-of-Thought evaluation (score {node.get('score', 0)}).")
            if nid and nid == winner_id:
                self.record_evidence(hyp.id, polarity="support", weight=0.7, source="tot_selection",
                                     summary=f"Selected as winning branch in run {run_id or 'local'} (score {node.get('score', 0)}).")
        return self.summarize_topic(clean_problem)
