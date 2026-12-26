from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import re
import time
from typing import Any

from core.indexer import SKIP_DIR_NAMES, SUPPORTED_EXTS, chunk_file

logger = logging.getLogger("kiri.synapses.foresight_indexer")

_EXT_PATTERN = "|".join(re.escape(ext.lstrip(".")) for ext in sorted(SUPPORTED_EXTS, key=len, reverse=True))
_PATH_REF_RE = re.compile(
    rf"(?<![A-Za-z0-9_.\-/\\])([A-Za-z0-9_.\-]+(?:[/\\][A-Za-z0-9_.\-]+)+\.(?:{_EXT_PATTERN}))(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_SECRET_NAME_RE = re.compile(r"(?:^\.env(?:\..*)?$|\.(?:pem|key|pfx|p12)$|credentials\.json$|secrets?\.json$)", re.IGNORECASE)


def _is_secret_path(path: Path) -> bool:
    return bool(_SECRET_NAME_RE.search(path.name))


def _iter_raw_path_refs(candidate: Mapping[str, Any]) -> list[str]:
    raw_refs: list[str] = []
    for key in ("files_in_scope", "files", "suggested_files"):
        vals = candidate.get(key)
        if isinstance(vals, (list, tuple, set)):
            raw_refs.extend(str(v).strip() for v in vals if str(v).strip())
    evidence = candidate.get("evidence")
    if isinstance(evidence, Mapping):
        blueprint = evidence.get("blueprint")
        if isinstance(blueprint, Mapping):
            bp_files = blueprint.get("files_in_scope")
            if isinstance(bp_files, (list, tuple, set)):
                raw_refs.extend(str(v).strip() for v in bp_files if str(v).strip())
    for text_key in ("title", "rationale", "prompt_payload", "problem_statement", "proposed_architecture"):
        txt = candidate.get(text_key)
        if txt:
            for match in _PATH_REF_RE.findall(str(txt)):
                raw_refs.append(match.replace("\\", "/").strip())
    return raw_refs


def extract_candidate_file_paths(
    candidates: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | str | None = None,
    max_files: int = 12,
) -> list[Path]:
    """Extract deduplicated, safe, existing workspace file paths from Foresight candidates."""
    eff_max = max(1, min(64, int(max_files)))
    ws_root: Path | None = None
    if workspace_root:
        try:
            ws_root = Path(workspace_root).resolve()
        except OSError:
            ws_root = None

    resolved_out: list[Path] = []
    seen: set[str] = set()

    for cand in candidates:
        if not isinstance(cand, Mapping):
            continue
        for raw_ref in _iter_raw_path_refs(cand):
            cleaned = raw_ref.strip().strip("'\"`(),;:")
            if not cleaned:
                continue
            p = Path(cleaned)
            try:
                if p.is_absolute():
                    full = p.resolve()
                elif ws_root is not None:
                    full = (ws_root / p).resolve()
                else:
                    full = (Path.cwd() / p).resolve()
            except OSError:
                continue

            if ws_root is not None and not full.is_relative_to(ws_root):
                continue
            if _is_secret_path(full):
                continue
            try:
                rel_parts = full.relative_to(ws_root).parts if ws_root is not None else full.parts
            except ValueError:
                continue
            if any(part in SKIP_DIR_NAMES for part in rel_parts[:-1]):
                continue
            if full.suffix.lower() not in SUPPORTED_EXTS:
                continue
            if not full.exists() or not full.is_file():
                continue

            key = str(full).casefold()
            if key in seen:
                continue
            seen.add(key)
            resolved_out.append(full)
            if len(resolved_out) >= eff_max:
                return resolved_out

    return resolved_out


class ForesightIndexerSynapse:
    """Event-driven cross-lobe bridge that pre-warms KnowledgeIndexer chunks from Foresight predictions."""

    def __init__(self) -> None:
        self.total_runs: int = 0
        self.total_failures: int = 0
        self.total_files_warmed: int = 0
        self.total_chunks_warmed: int = 0
        self.dead_letters: deque[dict[str, Any]] = deque(maxlen=32)
        self.last_report: dict[str, Any] | None = None

    @staticmethod
    def _emit_event(bus: Any, topic: str, payload: dict[str, Any]) -> None:
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(
                Event(
                    topic=topic,
                    payload=payload,
                    source="foresight_indexer_synapse",
                    priority=Priority.LOW,
                )
            )
        except Exception as exc:
            logger.warning("ForesightIndexerSynapse failed to emit event %s: %s", topic, exc)

    def prewarm_candidates(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        indexer: Any = None,
        workspace_root: Path | str | None = None,
        kind: str = "workspace",
        max_files: int = 12,
        warm_vector_cache: bool = True,
        chunk_fallback: bool = False,
        max_attempts: int = 2,
        retry_backoff_s: float = 0.05,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Pre-warm indexer chunks and vector cache for files referenced by Foresight candidates."""
        t0 = time.perf_counter()
        target_files = extract_candidate_file_paths(
            candidates,
            workspace_root=workspace_root,
            max_files=max_files,
        )
        ws_root_str = str(Path(workspace_root).resolve()) if workspace_root else ""

        if not target_files:
            report: dict[str, Any] = {
                "status": "no_targets",
                "candidate_count": len(candidates),
                "target_files": [],
                "files_indexed": 0,
                "files_skipped": 0,
                "chunks_ready": 0,
                "vector_cache_warmed": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            self.last_report = report
            return report

        if indexer is None and not chunk_fallback:
            report = {
                "status": "skipped_no_indexer",
                "candidate_count": len(candidates),
                "target_files": [str(p) for p in target_files],
                "files_indexed": 0,
                "files_skipped": 0,
                "chunks_ready": 0,
                "vector_cache_warmed": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            self.last_report = report
            return report

        files_indexed = 0
        files_skipped = 0
        chunks_ready = 0
        warmed_files: list[str] = []
        vector_cache_warmed = False
        status = "prewarmed"
        attempts = max(1, min(5, int(max_attempts)))
        attempt_used = 1

        if indexer is not None:
            last_exc: Exception | None = None
            for attempt in range(1, attempts + 1):
                attempt_used = attempt
                try:
                    files_indexed = 0
                    files_skipped = 0
                    chunks_ready = 0
                    warmed_files = []
                    vector_cache_warmed = False
                    if hasattr(indexer, "prewarm_files") and callable(indexer.prewarm_files):
                        res = indexer.prewarm_files(
                            target_files,
                            root_path=ws_root_str or None,
                            kind=kind,
                            warm_vector_cache=warm_vector_cache,
                            max_files=max_files,
                            bus=bus,
                        )
                        if isinstance(res, Mapping):
                            files_indexed = int(res.get("files_indexed") or 0)
                            files_skipped = int(res.get("files_skipped") or 0)
                            chunks_ready = int(res.get("chunks_ready") or 0)
                            warmed_files = [str(p) for p in (res.get("warmed_files") or ())]
                            vector_cache_warmed = bool(res.get("vector_cache_warmed", False))
                    elif hasattr(indexer, "index_file") and callable(indexer.index_file):
                        for fp in target_files:
                            res = indexer.index_file(fp, kind=kind, root_path=ws_root_str or fp.parent, bus=bus)
                            if isinstance(res, Mapping):
                                if res.get("indexed"):
                                    files_indexed += 1
                                elif res.get("skipped"):
                                    files_skipped += 1
                                c_cnt = int(res.get("chunks_indexed") or 0)
                                if c_cnt > 0:
                                    chunks_ready += c_cnt
                                    warmed_files.append(str(res.get("file_path") or fp))
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < attempts and retry_backoff_s > 0:
                        time.sleep(float(retry_backoff_s) * attempt)

            if last_exc is not None:
                err_msg = f"{type(last_exc).__name__}: {last_exc}"
                dl_entry = {
                    "error": err_msg,
                    "attempts": attempts,
                    "target_files": [str(p) for p in target_files],
                    "workspace_root": ws_root_str,
                    "ts": time.time(),
                }
                self.dead_letters.append(dl_entry)
                self.total_failures += 1
                logger.warning(
                    "ForesightIndexerSynapse prewarm failed after %d attempt(s) for %d file(s): %s",
                    attempts,
                    len(target_files),
                    err_msg,
                )
                failed_report: dict[str, Any] = {
                    "status": "failed",
                    "candidate_count": len(candidates),
                    "target_files": [str(p) for p in target_files],
                    "warmed_files": [],
                    "files_indexed": 0,
                    "files_skipped": 0,
                    "chunks_ready": 0,
                    "vector_cache_warmed": False,
                    "attempts": attempts,
                    "error": err_msg,
                    "dead_letter_count": len(self.dead_letters),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
                self.last_report = failed_report
                self._emit_event(bus, "synapse.foresight_indexer.failed", failed_report)
                return failed_report
        else:
            status = "chunked_only"
            for fp in target_files:
                try:
                    raw_chunks = chunk_file(fp)
                except Exception as exc:
                    logger.warning("Fallback chunking failed for %s: %s", fp, exc)
                    continue
                if raw_chunks:
                    chunks_ready += len(raw_chunks)
                    warmed_files.append(str(fp))

        report = {
            "status": status,
            "candidate_count": len(candidates),
            "target_files": [str(p) for p in target_files],
            "warmed_files": warmed_files,
            "files_indexed": files_indexed,
            "files_skipped": files_skipped,
            "chunks_ready": chunks_ready,
            "vector_cache_warmed": vector_cache_warmed,
            "attempts": attempt_used,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        self.total_runs += 1
        self.total_files_warmed += len(warmed_files)
        self.total_chunks_warmed += chunks_ready
        self.last_report = report
        self._emit_event(bus, "synapse.foresight_indexer.prewarmed", report)
        return report


_DEFAULT_SYNAPSE = ForesightIndexerSynapse()


def foresight_indexer_synapse(
    candidates: Sequence[Mapping[str, Any]],
    *,
    indexer: Any = None,
    workspace_root: Path | str | None = None,
    kind: str = "workspace",
    max_files: int = 12,
    warm_vector_cache: bool = True,
    chunk_fallback: bool = False,
    max_attempts: int = 2,
    retry_backoff_s: float = 0.05,
    bus: Any = None,
) -> dict[str, Any]:
    """Pre-warm KnowledgeIndexer RAG chunks for workspace files predicted by Foresight."""
    return _DEFAULT_SYNAPSE.prewarm_candidates(
        candidates,
        indexer=indexer,
        workspace_root=workspace_root,
        kind=kind,
        max_files=max_files,
        warm_vector_cache=warm_vector_cache,
        chunk_fallback=chunk_fallback,
        max_attempts=max_attempts,
        retry_backoff_s=retry_backoff_s,
        bus=bus,
    )
