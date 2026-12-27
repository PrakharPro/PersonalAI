"""Darwin Gödel MAP-Elites cognitive lineage archive backed by SQLite."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
import uuid


def _norm_key(value: str | None, fallback: str) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned else fallback


def classify_loc_bin(count: int) -> str:
    """Bucket a token or LOC count into a MAP-Elites size niche."""
    n = max(0, int(count or 0))
    if n <= 60:
        return "small"
    if n <= 160:
        return "medium"
    return "large"


def classify_gear(
    route_or_mode: str | None = None,
    *,
    has_replay: bool = False,
    has_lessons: bool = False,
) -> str:
    """Normalize an execution route or evolution mode into a MAP-Elites gear niche."""
    mode = str(route_or_mode or "").strip().lower()
    if mode in ("fast", "reflex"):
        return "fast"
    if mode in ("mcts", "branch_and_critic"):
        return "mcts"
    if mode == "strict":
        return "strict"
    if mode == "autopsy":
        return "autopsy"
    if has_replay and has_lessons:
        return "mcts"
    return "agent"


class GodelLineageArchive:
    """SQLite-backed MAP-Elites archive tracking (domain, gear, loc_bin) elites and parent chains."""

    def __init__(self, db_path: Path | str = Path("data/godel_lineage_archive.sqlite3")) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.commit()
            except Exception:
                if write:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect(write=True) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lineage_variants (
                    variant_id TEXT PRIMARY KEY,
                    parent_id TEXT,
                    domain TEXT NOT NULL,
                    gear TEXT NOT NULL,
                    loc_bin TEXT NOT NULL,
                    score REAL NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'prompt_evolver',
                    depth INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lineage_parent ON lineage_variants(parent_id);
                CREATE INDEX IF NOT EXISTS idx_lineage_cell ON lineage_variants(domain, gear, loc_bin, score DESC);

                CREATE TABLE IF NOT EXISTS map_elites_cells (
                    domain TEXT NOT NULL,
                    gear TEXT NOT NULL,
                    loc_bin TEXT NOT NULL,
                    variant_id TEXT NOT NULL,
                    score REAL NOT NULL,
                    replacements INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (domain, gear, loc_bin)
                );
                """
            )

    def close(self) -> None:
        """No persistent connections are held; provided for lifecycle symmetry."""
        return None

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        raw_meta = row["metadata_json"] if "metadata_json" in keys else "{}"
        try:
            metadata = json.loads(str(raw_meta or "{}"))
            if not isinstance(metadata, dict):
                metadata = {}
        except Exception:
            metadata = {}
        out: dict[str, Any] = {
            "variant_id": str(row["variant_id"]),
            "parent_id": str(row["parent_id"]) if row["parent_id"] is not None else None,
            "domain": str(row["domain"]),
            "gear": str(row["gear"]),
            "loc_bin": str(row["loc_bin"]),
            "score": float(row["score"]),
            "summary": str(row["summary"]),
            "source": str(row["source"]),
            "depth": int(row["depth"]),
            "metadata": metadata,
            "created_at": float(row["created_at"]),
        }
        if "replacements" in keys and row["replacements"] is not None:
            out["replacements"] = int(row["replacements"])
        return out

    def record_variant(
        self,
        domain: str,
        gear: str,
        loc_bin: str,
        score: float,
        parent_id: str | None = None,
        summary: str = "",
        *,
        source: str = "prompt_evolver",
        metadata: Mapping[str, Any] | None = None,
        variant_id: str | None = None,
    ) -> str:
        """Record a cognitive variant and promote it into its (domain, gear, loc_bin) cell if elite."""
        dom = _norm_key(domain, "general")
        gr = _norm_key(gear, "agent")
        lb = _norm_key(loc_bin, "medium")
        val = round(float(score), 6)
        pid = str(parent_id).strip() if parent_id else None
        vid = str(variant_id).strip() if variant_id else f"var_{uuid.uuid4().hex[:12]}"
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False, sort_keys=True)
        now = time.time()

        with self._connect(write=True) as conn:
            depth = 0
            if pid:
                parent_row = conn.execute(
                    "SELECT depth FROM lineage_variants WHERE variant_id = ?",
                    (pid,),
                ).fetchone()
                if parent_row is not None:
                    depth = int(parent_row["depth"]) + 1

            conn.execute(
                """
                INSERT INTO lineage_variants
                    (variant_id, parent_id, domain, gear, loc_bin, score, summary, source, depth, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (vid, pid, dom, gr, lb, val, str(summary or ""), _norm_key(source, "prompt_evolver"), depth, meta_json, now),
            )

            existing = conn.execute(
                "SELECT variant_id, score, replacements FROM map_elites_cells WHERE domain = ? AND gear = ? AND loc_bin = ?",
                (dom, gr, lb),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO map_elites_cells (domain, gear, loc_bin, variant_id, score, replacements, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (dom, gr, lb, vid, val, now),
                )
            elif val > float(existing["score"]):
                conn.execute(
                    """
                    UPDATE map_elites_cells
                       SET variant_id = ?, score = ?, replacements = ?, updated_at = ?
                     WHERE domain = ? AND gear = ? AND loc_bin = ?
                    """,
                    (vid, val, int(existing["replacements"]) + 1, now, dom, gr, lb),
                )
        return vid

    def get_variant(self, variant_id: str) -> dict[str, Any] | None:
        if not variant_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM lineage_variants WHERE variant_id = ?",
                (str(variant_id),),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_cell_elite(self, domain: str, gear: str, loc_bin: str) -> dict[str, Any] | None:
        dom = _norm_key(domain, "general")
        gr = _norm_key(gear, "agent")
        lb = _norm_key(loc_bin, "medium")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT v.*, c.replacements
                  FROM map_elites_cells c
                  JOIN lineage_variants v ON v.variant_id = c.variant_id
                 WHERE c.domain = ? AND c.gear = ? AND c.loc_bin = ?
                """,
                (dom, gr, lb),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def sample_diverse(
        self,
        limit: int = 4,
        *,
        domain: str | None = None,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """Greedily select cell elites maximizing unseen (domain, gear, loc_bin) coverage."""
        cap = max(0, int(limit or 0))
        if cap == 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if domain is not None and str(domain).strip():
            clauses.append("c.domain = ?")
            params.append(_norm_key(domain, "general"))
        if min_score is not None:
            clauses.append("c.score >= ?")
            params.append(float(min_score))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT v.*, c.replacements
                  FROM map_elites_cells c
                  JOIN lineage_variants v ON v.variant_id = c.variant_id
                  {where_sql}
                 ORDER BY c.score DESC, v.created_at DESC
                """,
                tuple(params),
            ).fetchall()

        remaining = [self._row_to_dict(r) for r in rows]
        selected: list[dict[str, Any]] = []
        seen_domains: set[str] = set()
        seen_gears: set[str] = set()
        seen_bins: set[str] = set()

        while remaining and len(selected) < cap:
            best_idx = 0
            best_key: tuple[int, float, int] = (-1, float("-inf"), 0)
            for idx, item in enumerate(remaining):
                novelty = (
                    int(item["domain"] not in seen_domains)
                    + int(item["gear"] not in seen_gears)
                    + int(item["loc_bin"] not in seen_bins)
                )
                key = (novelty, float(item["score"]), -idx)
                if key > best_key:
                    best_key = key
                    best_idx = idx
            chosen = remaining.pop(best_idx)
            selected.append(chosen)
            seen_domains.add(chosen["domain"])
            seen_gears.add(chosen["gear"])
            seen_bins.add(chosen["loc_bin"])

        return selected

    def lineage_chain(self, variant_id: str) -> list[dict[str, Any]]:
        """Return ordered parent-to-child chain [root, ..., variant_id] with cycle protection."""
        if not variant_id:
            return []
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        current_id: str | None = str(variant_id)

        with self._connect() as conn:
            while current_id and current_id not in seen:
                seen.add(current_id)
                row = conn.execute(
                    "SELECT * FROM lineage_variants WHERE variant_id = ?",
                    (current_id,),
                ).fetchone()
                if row is None:
                    break
                entry = self._row_to_dict(row)
                chain.append(entry)
                current_id = entry["parent_id"]

        chain.reverse()
        return chain

    def summarize_archive(self) -> dict[str, Any]:
        """Summarize occupancy, niche diversity, and lineage depth across the archive."""
        with self._connect() as conn:
            total_variants = int(conn.execute("SELECT COUNT(*) FROM lineage_variants").fetchone()[0])
            max_depth = int(conn.execute("SELECT COALESCE(MAX(depth), 0) FROM lineage_variants").fetchone()[0])
            rows = conn.execute(
                """
                SELECT v.*, c.replacements
                  FROM map_elites_cells c
                  JOIN lineage_variants v ON v.variant_id = c.variant_id
                 ORDER BY c.score DESC, v.created_at DESC
                """
            ).fetchall()

        elites = [self._row_to_dict(r) for r in rows]
        scores = [float(e["score"]) for e in elites]
        return {
            "total_variants": total_variants,
            "occupied_cells": len(elites),
            "domains": sorted({e["domain"] for e in elites}),
            "gears": sorted({e["gear"] for e in elites}),
            "loc_bins": sorted({e["loc_bin"] for e in elites}),
            "best_score": max(scores) if scores else 0.0,
            "mean_elite_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "max_lineage_depth": max_depth,
            "elites": elites,
        }
