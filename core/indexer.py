from __future__ import annotations

import ast
import asyncio
import logging
import math
import os
import re
import sqlite3
import struct
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from core.memory import Embedder, HashingEmbedder, create_embedder, extract_retrieval_query

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:
    _np = None

logger = logging.getLogger(__name__)

DEFAULT_INDEX_DB_PATH: Final[Path] = Path("data") / "knowledge_index.db"
MAX_FILE_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MiB
RRF_K: Final[int] = 60

SKIP_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        "data",
        ".rsi_worktrees",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".nuxt",
        "target",
        "bin",
        "obj",
        ".idea",
        ".vscode",
        "coverage",
    }
)
SKIP_FILE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        "poetry.lock",
        "cargo.lock",
        "uv.lock",
        "composer.lock",
        "gemfile.lock",
    }
)

PYTHON_EXTS: Final[frozenset[str]] = frozenset({".py", ".pyw", ".pyi"})
CODE_REGEX_EXTS: Final[frozenset[str]] = frozenset(
    {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".rs", ".go", ".cs", ".java", ".c", ".h", ".cpp", ".hpp"}
)
MARKDOWN_EXTS: Final[frozenset[str]] = frozenset({".md", ".mdx"})
TEXT_CONFIG_EXTS: Final[frozenset[str]] = frozenset(
    {".txt", ".json", ".toml", ".yaml", ".yml", ".sql", ".html", ".htm", ".css", ".scss", ".xml", ".ini", ".cfg", ".sh", ".ps1", ".bat"}
)
PDF_EXTS: Final[frozenset[str]] = frozenset({".pdf"})
DOCX_EXTS: Final[frozenset[str]] = frozenset({".docx"})
SUPPORTED_EXTS: Final[frozenset[str]] = (
    PYTHON_EXTS | CODE_REGEX_EXTS | MARKDOWN_EXTS | TEXT_CONFIG_EXTS | PDF_EXTS | DOCX_EXTS
)

_CODE_SYMBOL_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
    r"|(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|type|enum|struct|trait|impl)\s+([A-Za-z_$][\w$:<>, ]*)"
    r"|(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_][\w]*)"
    r"|func\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)"
    r"|(?:public|private|protected|internal|static|async|virtual|override|sealed|final)\s+(?:[\w<>\[\]?,. ]+\s+)?([A-Za-z_][\w]*)\s*\("
    r")",
    flags=re.MULTILINE,
)
_MD_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_CAMEL_BOUNDARY_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CODE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[_\-./\\:\s]+")
_RAW_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_]+(?:[.\-/\\:][A-Za-z0-9_]+)*")
_SYM_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"\s+\((?:part\s+\d+|top)\)\s*$", flags=re.IGNORECASE)
_ALNUM_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_CODE_GLUE_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it", "of", "on", "or", "the", "to", "with"}
)


def _expand_code_tokens(
    text: str | Sequence[str],
    *,
    max_tokens: int = 32,
    drop_stopwords: bool = False,
) -> list[str]:
    """Expand camelCase, snake_case, acronyms, and file path segments into searchable lowercase tokens."""
    parts = [text] if isinstance(text, str) else [str(item or "") for item in text]
    out: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> bool:
        clean = tok.strip("._-/\\:").casefold()
        if not clean:
            return False
        if len(clean) < 2 and clean not in ("c", "r", "go"):
            return False
        if drop_stopwords and clean in _CODE_GLUE_STOPWORDS:
            return False
        if clean in seen:
            return False
        seen.add(clean)
        out.append(clean)
        return len(out) >= max_tokens

    for part in parts:
        for raw_span in _RAW_IDENT_RE.findall(part):
            if _add(raw_span):
                return out
            path_segs = [seg for seg in re.split(r"[/\\]+", raw_span) if seg]
            for seg in path_segs:
                if _add(seg):
                    return out
                if "." in seg:
                    stem = seg.rsplit(".", 1)[0]
                    if stem and _add(stem):
                        return out
                for sub in _CODE_SPLIT_RE.split(seg):
                    if not sub:
                        continue
                    if _add(sub):
                        return out
                    camel_parts = _CAMEL_BOUNDARY_RE.split(sub)
                    if len(camel_parts) > 1:
                        for cp in camel_parts:
                            if _add(cp):
                                return out
    return out


def _relative_path_hint(file_path: str, root_path: str | None = None) -> str:
    """Return a normalized path relative to `root_path` (or basename fallback) so parent/temp dirs never leak."""
    fp_str = str(file_path or "")
    if root_path:
        try:
            return Path(fp_str).relative_to(Path(root_path)).as_posix()
        except (ValueError, OSError):
            pass
    try:
        return Path(fp_str).name or fp_str
    except Exception:
        return fp_str


def _build_chunk_embed_text(file_path: str, chunk: RawChunk, *, root_path: str | None = None) -> str:
    """Build enriched embedding text combining symbol, path hint, expanded identifiers, and chunk content."""
    path_hint = _relative_path_hint(file_path, root_path)
    header_src = f"{chunk.symbol} {path_hint}".strip()
    header_tokens = " ".join(_expand_code_tokens(header_src, max_tokens=24, drop_stopwords=True))
    body_tokens = " ".join(_expand_code_tokens(chunk.content[:1200], max_tokens=48, drop_stopwords=True))
    sections: list[str] = []
    if chunk.symbol:
        sections.append(chunk.symbol)
    if path_hint:
        sections.append(path_hint)
    if header_tokens:
        sections.append(header_tokens)
    if body_tokens:
        sections.append(body_tokens)
    if chunk.content:
        sections.append(chunk.content)
    return "\n".join(sections)


def _build_fts_fields(
    file_path: str,
    symbol: str,
    content: str,
    *,
    root_path: str | None = None,
) -> tuple[str, str, str]:
    """Build code-token-expanded `(content, symbol, file_path)` strings for standalone FTS5 indexing."""
    sym_clean = str(symbol or "").strip()
    sym_exp = " ".join(
        t for t in _expand_code_tokens(sym_clean, max_tokens=24, drop_stopwords=True) if t != sym_clean.casefold()
    )
    fts_symbol = f"{sym_clean} {sym_exp}".strip() if sym_exp else sym_clean

    path_hint = _relative_path_hint(file_path, root_path)
    path_exp = " ".join(
        t for t in _expand_code_tokens(path_hint, max_tokens=24, drop_stopwords=True) if t != path_hint.casefold()
    )
    fts_path = f"{path_hint} {path_exp}".strip() if path_exp else path_hint

    body = str(content or "")
    body_exp = " ".join(_expand_code_tokens(body[:1200], max_tokens=48, drop_stopwords=True))
    fts_content = f"{body}\n{body_exp}" if body_exp else body
    return fts_content, fts_symbol, fts_path


@dataclass(slots=True)
class _VectorCacheEntry:
    chunk_ids: tuple[int, ...]
    dim: int
    matrix: Any
    is_numpy: bool
    version: int


@dataclass(frozen=True, slots=True)
class RawChunk:
    kind: str
    symbol: str
    start_line: int
    end_line: int
    content: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _norm_path(path: Path | str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


def _pack_vec(vec: Sequence[float]) -> bytes:
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *(float(v) for v in vec))


def _cosine_dot(query_vec: Sequence[float], blob: bytes) -> float:
    if not blob or not query_vec:
        return 0.0
    if _np is not None:
        arr = _np.frombuffer(blob, dtype=_np.float32)
        if arr.size != len(query_vec):
            return 0.0
        q = _np.asarray(query_vec, dtype=_np.float32)
        return float(_np.dot(q, arr))
    arr_f = array("f")
    arr_f.frombytes(blob)
    if len(arr_f) != len(query_vec):
        return 0.0
    return float(sum(a * b for a, b in zip(query_vec, arr_f)))


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _split_long_lines(
    lines: Sequence[str],
    *,
    base_line: int,
    kind: str,
    symbol: str,
    max_chars: int = 1600,
    overlap_lines: int = 4,
) -> list[RawChunk]:
    chunks: list[RawChunk] = []
    n = len(lines)
    if n == 0:
        return chunks
    idx = 0
    part = 0
    while idx < n:
        acc: list[str] = []
        acc_len = 0
        start_i = idx
        while idx < n and (not acc or acc_len + len(lines[idx]) + 1 <= max_chars):
            acc.append(lines[idx])
            acc_len += len(lines[idx]) + 1
            idx += 1
        text = "\n".join(acc).strip()
        if text:
            part += 1
            sym = symbol if (start_i == 0 and idx >= n) else f"{symbol} (part {part})"
            chunks.append(
                RawChunk(
                    kind=kind,
                    symbol=sym,
                    start_line=base_line + start_i,
                    end_line=base_line + idx - 1,
                    content=text,
                )
            )
        if idx >= n:
            break
        idx = max(start_i + 1, idx - overlap_lines)
    return chunks


def chunk_python_source(source: str, *, file_label: str = "") -> list[RawChunk]:
    """AST-based chunker extracting Python functions, classes, and methods with exact line numbers."""
    lines = source.splitlines()
    if not lines:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _split_long_lines(lines, base_line=1, kind="code", symbol=file_label or "module")

    chunks: list[RawChunk] = []
    covered_ranges: list[tuple[int, int]] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = max(1, int(getattr(node, "lineno", 1)))
            end = max(start, int(getattr(node, "end_lineno", start)))
            seg = lines[start - 1 : end]
            chunks.extend(_split_long_lines(seg, base_line=start, kind="function", symbol=node.name))
            covered_ranges.append((start, end))
        elif isinstance(node, ast.ClassDef):
            c_start = max(1, int(getattr(node, "lineno", 1)))
            c_end = max(c_start, int(getattr(node, "end_lineno", c_start)))
            covered_ranges.append((c_start, c_end))
            methods = [m for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            class_text_len = sum(len(ln) + 1 for ln in lines[c_start - 1 : c_end])
            if methods and class_text_len > 1400:
                first_m_start = min(int(getattr(m, "lineno", c_end)) for m in methods)
                header_lines = lines[c_start - 1 : max(c_start, first_m_start - 1)]
                header_txt = "\n".join(header_lines).strip()
                if header_txt:
                    chunks.append(
                        RawChunk(
                            kind="class",
                            symbol=node.name,
                            start_line=c_start,
                            end_line=max(c_start, first_m_start - 1),
                            content=header_txt,
                        )
                    )
                for m in methods:
                    m_start = max(1, int(getattr(m, "lineno", c_start)))
                    m_end = max(m_start, int(getattr(m, "end_lineno", m_start)))
                    seg = lines[m_start - 1 : m_end]
                    chunks.extend(
                        _split_long_lines(seg, base_line=m_start, kind="method", symbol=f"{node.name}.{m.name}")
                    )
            else:
                seg = lines[c_start - 1 : c_end]
                chunks.extend(_split_long_lines(seg, base_line=c_start, kind="class", symbol=node.name))

    # Capture module-level definitions/imports if not covered or if file had no functions/classes
    if not chunks:
        return _split_long_lines(lines, base_line=1, kind="module", symbol=file_label or "module")

    first_def = min(r[0] for r in covered_ranges)
    if first_def > 1:
        preamble = lines[: first_def - 1]
        if "\n".join(preamble).strip():
            chunks.insert(
                0,
                RawChunk(
                    kind="module",
                    symbol=f"{file_label or 'module'} (top)",
                    start_line=1,
                    end_line=first_def - 1,
                    content="\n".join(preamble).strip()[:1600],
                ),
            )
    return chunks


def chunk_regex_code(source: str, *, file_label: str = "") -> list[RawChunk]:
    """Regex symbol splitter for JS/TS/Rust/Go/C#/Java/C++."""
    lines = source.splitlines()
    if not lines:
        return []
    anchors: list[tuple[int, str]] = []
    for i, ln in enumerate(lines, start=1):
        m = _CODE_SYMBOL_RE.match(ln)
        if m:
            sym = next((g.strip() for g in m.groups() if g and g.strip()), "")
            if sym and sym not in ("if", "for", "while", "switch", "catch", "return"):
                anchors.append((i, sym.split()[0][:80]))
    if not anchors:
        return _split_long_lines(lines, base_line=1, kind="code", symbol=file_label or "file")

    chunks: list[RawChunk] = []
    if anchors[0][0] > 1:
        pre = lines[: anchors[0][0] - 1]
        if "\n".join(pre).strip():
            chunks.extend(_split_long_lines(pre, base_line=1, kind="module", symbol=f"{file_label or 'file'} (top)"))
    for idx, (start_ln, sym) in enumerate(anchors):
        end_ln = (anchors[idx + 1][0] - 1) if (idx + 1 < len(anchors)) else len(lines)
        seg = lines[start_ln - 1 : end_ln]
        chunks.extend(_split_long_lines(seg, base_line=start_ln, kind="symbol", symbol=sym))
    return chunks


def chunk_markdown(source: str, *, file_label: str = "") -> list[RawChunk]:
    """Heading-aware Markdown chunker splitting on `#`, `##`, `###`."""
    lines = source.splitlines()
    if not lines:
        return []
    sections: list[tuple[int, str, list[str]]] = []
    cur_start = 1
    cur_title = file_label or "Document"
    cur_buf: list[str] = []

    for ln_no, ln in enumerate(lines, start=1):
        m = _MD_HEADING_RE.match(ln)
        if m:
            if "\n".join(cur_buf).strip():
                sections.append((cur_start, cur_title, cur_buf))
            cur_start = ln_no
            cur_title = m.group(2).strip()[:120]
            cur_buf = [ln]
        else:
            cur_buf.append(ln)
    if "\n".join(cur_buf).strip():
        sections.append((cur_start, cur_title, cur_buf))

    chunks: list[RawChunk] = []
    for start_ln, title, buf in sections:
        chunks.extend(_split_long_lines(buf, base_line=start_ln, kind="markdown", symbol=title, max_chars=1800))
    return chunks


def chunk_pdf(path: Path) -> list[RawChunk]:
    try:
        import fitz  # type: ignore[import-not-found]
    except Exception:
        return []
    chunks: list[RawChunk] = []
    try:
        with fitz.open(str(path)) as doc:
            for pno in range(len(doc)):
                text = (doc[pno].get_text("text") or "").strip()
                if not text:
                    continue
                lines = text.splitlines()
                chunks.extend(
                    _split_long_lines(
                        lines,
                        base_line=pno + 1,
                        kind="pdf",
                        symbol=f"Page {pno + 1}",
                        max_chars=1800,
                        overlap_lines=2,
                    )
                )
    except Exception as exc:
        logger.debug("Skipping PDF %s: %s", path, exc)
    return chunks


def chunk_docx(path: Path) -> list[RawChunk]:
    try:
        import docx  # type: ignore[import-not-found]
    except Exception:
        return []
    chunks: list[RawChunk] = []
    try:
        doc = docx.Document(str(path))
        cur_heading = path.stem
        cur_lines: list[str] = []
        line_idx = 1
        sec_start = 1

        def _flush() -> None:
            nonlocal cur_lines
            if cur_lines:
                chunks.extend(
                    _split_long_lines(
                        cur_lines,
                        base_line=sec_start,
                        kind="docx",
                        symbol=cur_heading,
                        max_chars=1800,
                        overlap_lines=2,
                    )
                )
                cur_lines = []

        for para in doc.paragraphs:
            txt = (para.text or "").strip()
            if not txt:
                continue
            style_name = str(getattr(getattr(para, "style", None), "name", "") or "").lower()
            if style_name.startswith("heading"):
                _flush()
                cur_heading = txt[:120]
                sec_start = line_idx
                cur_lines = [txt]
            else:
                cur_lines.append(txt)
            line_idx += 1
        _flush()

        for t_idx, table in enumerate(doc.tables, start=1):
            t_rows: list[str] = []
            for row in table.rows:
                cells = [" ".join(c.text.split()) for c in row.cells]
                if any(cells):
                    t_rows.append(" | ".join(cells))
            if t_rows:
                chunks.extend(
                    _split_long_lines(
                        t_rows,
                        base_line=line_idx,
                        kind="docx_table",
                        symbol=f"Table {t_idx}",
                        max_chars=1800,
                        overlap_lines=1,
                    )
                )
                line_idx += len(t_rows)
    except Exception as exc:
        logger.debug("Skipping DOCX %s: %s", path, exc)
    return chunks


def chunk_file(path: Path) -> list[RawChunk]:
    """Dispatch file to the appropriate AST/heading/document/text chunker."""
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return []
    if ext in PDF_EXTS:
        return chunk_pdf(path)
    if ext in DOCX_EXTS:
        return chunk_docx(path)
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if len(raw) > MAX_FILE_BYTES or _is_binary_bytes(raw[:4096]):
        return []
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return []
    label = path.name
    if ext in PYTHON_EXTS:
        return chunk_python_source(text, file_label=label)
    if ext in CODE_REGEX_EXTS:
        return chunk_regex_code(text, file_label=label)
    if ext in MARKDOWN_EXTS:
        return chunk_markdown(text, file_label=label)
    return _split_long_lines(text.splitlines(), base_line=1, kind="text", symbol=label, max_chars=1400, overlap_lines=4)


class KnowledgeIndexer:
    """Incremental hybrid (FTS5 BM25 + vector cosine RRF) codebase & local docs RAG indexer."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_INDEX_DB_PATH,
        *,
        embedder: Embedder | None = None,
        embedder_backend: str = "auto",
        embedder_model: str = "minishlab/potion-base-8M",
        dim: int = 256,
        local_files_only: bool = True,
    ) -> None:
        self.db_path: Path | str = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._vec_cache: dict[tuple[str, str], _VectorCacheEntry] = {}
        self._vec_cache_version: int = 0
        self._change_hooks: list[Callable[[dict[str, Any]], Any]] = []
        self._recent_changes: deque[dict[str, Any]] = deque(maxlen=256)
        self._change_seq: int = 0
        if embedder is not None:
            self._embedder: Embedder = embedder
        else:
            cand = create_embedder(
                backend=embedder_backend,
                model_name=embedder_model,
                dim=dim,
                local_files_only=local_files_only,
            )
            # Validate local Model2Vec lazily without blocking or throwing if weights absent
            if embedder_backend == "auto" and not isinstance(cand, HashingEmbedder):
                try:
                    cand.warm_up()
                except Exception:
                    cand = HashingEmbedder(dim=dim)
            self._embedder = cand
        self.initialize()

    @property
    def embedder(self) -> Embedder:
        return self._embedder

    def _open_conn(self) -> sqlite3.Connection:
        if isinstance(self.db_path, Path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._open_conn()
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                conn.execute("COMMIT")

    def initialize(self) -> None:
        with self._write_tx() as conn:
            for ddl in (
                """
                CREATE TABLE IF NOT EXISTS knowledge_folders (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    path       TEXT NOT NULL UNIQUE,
                    label      TEXT NOT NULL DEFAULT '',
                    kind       TEXT NOT NULL DEFAULT 'docs' CHECK (kind IN ('workspace', 'docs')),
                    created_at TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS indexed_files (
                    path        TEXT PRIMARY KEY,
                    root_path   TEXT NOT NULL,
                    mtime_ns    INTEGER NOT NULL,
                    size_bytes  INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    indexed_at  TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_indexed_files_root ON indexed_files(root_path)",
                """
                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path  TEXT NOT NULL,
                    root_path  TEXT NOT NULL,
                    scope      TEXT NOT NULL,
                    kind       TEXT NOT NULL,
                    symbol     TEXT NOT NULL DEFAULT '',
                    start_line INTEGER NOT NULL DEFAULT 1,
                    end_line   INTEGER NOT NULL DEFAULT 1,
                    content    TEXT NOT NULL,
                    embedding  BLOB NOT NULL DEFAULT X''
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_file ON knowledge_chunks(file_path)",
                "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_root ON knowledge_chunks(root_path, scope)",
            ):
                conn.execute(ddl)

            fts_meta = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'knowledge_chunks_fts'"
            ).fetchone()
            needs_fts_migration = bool(
                fts_meta is not None and "content=" in str(fts_meta["sql"] or "").lower()
            )
            if needs_fts_migration:
                conn.execute("DROP TRIGGER IF EXISTS knowledge_chunks_ai")
                conn.execute("DROP TRIGGER IF EXISTS knowledge_chunks_ad")
                conn.execute("DROP TRIGGER IF EXISTS knowledge_chunks_au")
                conn.execute("DROP TABLE IF EXISTS knowledge_chunks_fts")

            for ddl in (
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_chunks_fts USING fts5(
                    content,
                    symbol,
                    file_path,
                    tokenize="porter unicode61 tokenchars '_-./'"
                )
                """,
                """
                CREATE TRIGGER IF NOT EXISTS knowledge_chunks_ai AFTER INSERT ON knowledge_chunks BEGIN
                    INSERT INTO knowledge_chunks_fts(rowid, content, symbol, file_path)
                    VALUES (new.id, new.content, new.symbol, new.file_path);
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS knowledge_chunks_ad AFTER DELETE ON knowledge_chunks BEGIN
                    DELETE FROM knowledge_chunks_fts WHERE rowid = old.id;
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS knowledge_chunks_au AFTER UPDATE OF content, symbol, file_path ON knowledge_chunks BEGIN
                    DELETE FROM knowledge_chunks_fts WHERE rowid = old.id;
                    INSERT INTO knowledge_chunks_fts(rowid, content, symbol, file_path)
                    VALUES (new.id, new.content, new.symbol, new.file_path);
                END
                """,
            ):
                conn.execute(ddl)

            if needs_fts_migration:
                existing_chunks = conn.execute(
                    "SELECT id, file_path, root_path, symbol, content FROM knowledge_chunks"
                ).fetchall()
                for row in existing_chunks:
                    fts_content, fts_symbol, fts_path = _build_fts_fields(
                        str(row["file_path"] or ""),
                        str(row["symbol"] or ""),
                        str(row["content"] or ""),
                        root_path=str(row["root_path"] or "") or None,
                    )
                    conn.execute(
                        "INSERT INTO knowledge_chunks_fts(rowid, content, symbol, file_path) VALUES (?, ?, ?, ?)",
                        (int(row["id"]), fts_content, fts_symbol, fts_path),
                    )

    def _invalidate_vector_cache(self) -> None:
        with self._lock:
            self._vec_cache.clear()
            self._vec_cache_version += 1

    def _get_vector_cache_entry(
        self,
        conn: sqlite3.Connection,
        *,
        cache_key: tuple[str, str],
        plain_where_sql: str,
        where_params: Sequence[Any],
        expected_dim: int,
    ) -> _VectorCacheEntry:
        """Return cached float32 matrix (or stdlib array tuple) for `(scope, root_path)`. Caller holds `self._lock`."""
        use_np = _np is not None
        cached = self._vec_cache.get(cache_key)
        if (
            cached is not None
            and cached.is_numpy == use_np
            and (not cached.chunk_ids or cached.dim == expected_dim)
        ):
            return cached

        rows_vec = conn.execute(
            f"SELECT c.id, c.embedding FROM knowledge_chunks c {plain_where_sql}",
            list(where_params),
        ).fetchall()
        expected_bytes = expected_dim * 4
        valid_ids: list[int] = []
        valid_blobs: list[bytes] = []
        for r in rows_vec:
            blob = r["embedding"]
            if not blob:
                continue
            b = bytes(blob)
            if len(b) != expected_bytes:
                continue
            valid_ids.append(int(r["id"]))
            valid_blobs.append(b)

        if use_np:
            if valid_ids:
                buf = b"".join(valid_blobs)
                mat: Any = _np.frombuffer(buf, dtype=_np.float32).reshape(len(valid_ids), expected_dim).copy()
            else:
                mat = _np.empty((0, expected_dim), dtype=_np.float32)
        else:
            arr_rows: list[array[float]] = []
            for b in valid_blobs:
                af = array("f")
                af.frombytes(b)
                arr_rows.append(af)
            mat = tuple(arr_rows)

        entry = _VectorCacheEntry(
            chunk_ids=tuple(valid_ids),
            dim=expected_dim,
            matrix=mat,
            is_numpy=use_np,
            version=self._vec_cache_version,
        )
        if len(self._vec_cache) >= 16 and cache_key not in self._vec_cache:
            oldest_key = next(iter(self._vec_cache))
            self._vec_cache.pop(oldest_key, None)
        self._vec_cache[cache_key] = entry
        return entry

    def close(self) -> None:
        with self._lock:
            self._vec_cache.clear()
            self._vec_cache_version += 1
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def register_change_hook(self, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        """Register an event-driven callback invoked on real index mutations; returns an idempotent unsubscribe."""
        if not callable(callback):
            raise TypeError("change hook callback must be callable.")
        with self._lock:
            if callback not in self._change_hooks:
                self._change_hooks.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._change_hooks.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def get_recent_changes(self, *, since_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        """Return shallow copies of recent index change events with `seq > since_seq` (oldest-to-newest)."""
        eff_since = int(since_seq)
        eff_limit = max(0, int(limit))
        if eff_limit == 0:
            return []
        with self._lock:
            matched = [dict(item) for item in self._recent_changes if int(item.get("seq", 0)) > eff_since]
        return matched[-eff_limit:]

    def _notify_change_hooks(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._change_seq += 1
            event: dict[str, Any] = {
                **payload,
                "seq": self._change_seq,
                "ts": float(payload.get("ts") or time.time()),
            }
            self._recent_changes.append(dict(event))
            hooks = list(self._change_hooks)
        for hook in hooks:
            try:
                hook(dict(event))
            except Exception:
                logger.debug("KnowledgeIndexer change hook failed", exc_info=True)

    @staticmethod
    def _emit_progress(bus: Any, payload: dict[str, Any]) -> None:
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(
                Event(topic="indexer.progress", payload=payload, source="indexer", priority=Priority.LOW)
            )
        except Exception:
            pass

    def _walk_supported_files(self, root: Path) -> list[Path]:
        if root.is_file():
            if root.name.lower() in SKIP_FILE_NAMES or root.name.startswith("~$"):
                return []
            return [root] if root.suffix.lower() in SUPPORTED_EXTS else []
        found: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES and not d.startswith(".git")]
            base = Path(dirpath)
            for fname in filenames:
                if fname.lower() in SKIP_FILE_NAMES or fname.startswith("~$"):
                    continue
                fp = base / fname
                if fp.suffix.lower() in SUPPORTED_EXTS:
                    found.append(fp)
        return found

    @staticmethod
    def _resolve_covering_root(
        conn: sqlite3.Connection,
        resolved_root: Path,
        clean_kind: str,
    ) -> tuple[str, bool]:
        """Return (storage_root_str, is_subpath) reusing any already-registered parent root of the same kind."""
        rows = conn.execute(
            "SELECT path FROM knowledge_folders WHERE kind = ?",
            (clean_kind,),
        ).fetchall()
        for r in rows:
            ex_p = Path(str(r["path"])).resolve()
            if resolved_root != ex_p and resolved_root.is_relative_to(ex_p):
                return str(ex_p), True
        return str(resolved_root), False

    def index_root(
        self,
        root_path: Path | str,
        *,
        kind: str = "workspace",
        bus: Any = None,
    ) -> dict[str, Any]:
        """Incrementally index all supported code/docs under `root_path`."""
        clean_kind = "workspace" if str(kind or "workspace").strip().lower() == "workspace" else "docs"
        root = Path(root_path).resolve()
        if not root.exists():
            raise FileNotFoundError(f"Index root does not exist: {root}")
        root_str = str(root)
        t0 = time.perf_counter()

        files_on_disk = self._walk_supported_files(root)
        disk_set: set[str] = set()
        with self._lock:
            conn = self._require_conn()
            storage_root_str, is_subpath = self._resolve_covering_root(conn, root, clean_kind)
            existing_rows = conn.execute(
                "SELECT path, mtime_ns, size_bytes FROM indexed_files WHERE root_path = ?",
                (storage_root_str,),
            ).fetchall()
        if is_subpath:
            existing_map: dict[str, tuple[int, int]] = {
                str(r["path"]): (int(r["mtime_ns"]), int(r["size_bytes"]))
                for r in existing_rows
                if Path(str(r["path"])).resolve().is_relative_to(root)
            }
        else:
            existing_map = {
                str(r["path"]): (int(r["mtime_ns"]), int(r["size_bytes"])) for r in existing_rows
            }

        self._emit_progress(
            bus,
            {
                "root_path": root_str,
                "kind": clean_kind,
                "status": "indexing",
                "files_total": len(files_on_disk),
                "files_scanned": 0,
                "files_indexed": 0,
                "files_skipped": 0,
                "chunks_indexed": 0,
            },
        )

        files_indexed = 0
        files_skipped = 0
        chunks_indexed = 0
        removed_empty = 0
        indexed_file_paths: list[str] = []

        for idx, fp in enumerate(files_on_disk, start=1):
            fp_str = str(fp.resolve())
            disk_set.add(fp_str)
            try:
                st = fp.stat()
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES:
                files_skipped += 1
                continue
            prev = existing_map.get(fp_str)
            if prev is not None and prev == (st.st_mtime_ns, st.st_size):
                files_skipped += 1
                continue

            raw_chunks = chunk_file(fp)
            if not raw_chunks:
                if prev is not None:
                    with self._write_tx() as conn:
                        conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
                        conn.execute("DELETE FROM indexed_files WHERE path = ?", (fp_str,))
                    removed_empty += 1
                files_skipped += 1
                continue

            texts = [_build_chunk_embed_text(fp_str, c, root_path=root_str) for c in raw_chunks]
            vectors = self._embedder.embed_batch(texts) if texts else []
            now_iso = _utc_now_iso()

            with self._write_tx() as conn:
                conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
                for ch, vec in zip(raw_chunks, vectors):
                    cur = conn.execute(
                        """
                        INSERT INTO knowledge_chunks (
                            file_path, root_path, scope, kind, symbol, start_line, end_line, content, embedding
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fp_str,
                            storage_root_str,
                            clean_kind,
                            ch.kind,
                            ch.symbol,
                            int(ch.start_line),
                            int(ch.end_line),
                            ch.content,
                            _pack_vec(vec),
                        ),
                    )
                    cid = int(cur.lastrowid)
                    fts_content, fts_symbol, fts_path = _build_fts_fields(
                        fp_str, ch.symbol, ch.content, root_path=storage_root_str
                    )
                    conn.execute("DELETE FROM knowledge_chunks_fts WHERE rowid = ?", (cid,))
                    conn.execute(
                        "INSERT INTO knowledge_chunks_fts(rowid, content, symbol, file_path) VALUES (?, ?, ?, ?)",
                        (cid, fts_content, fts_symbol, fts_path),
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO indexed_files (
                        path, root_path, mtime_ns, size_bytes, chunk_count, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (fp_str, storage_root_str, int(st.st_mtime_ns), int(st.st_size), len(raw_chunks), now_iso),
                )
            files_indexed += 1
            chunks_indexed += len(raw_chunks)
            indexed_file_paths.append(fp_str)

            if bus is not None and idx % 20 == 0:
                self._emit_progress(
                    bus,
                    {
                        "root_path": root_str,
                        "kind": clean_kind,
                        "status": "indexing",
                        "files_total": len(files_on_disk),
                        "files_scanned": idx,
                        "files_indexed": files_indexed,
                        "files_skipped": files_skipped,
                        "chunks_indexed": chunks_indexed,
                    },
                )

        # Clean up files removed from disk
        removed_paths = [p for p in existing_map.keys() if p not in disk_set]
        if removed_paths:
            with self._write_tx() as conn:
                for rp in removed_paths:
                    conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (rp,))
                    conn.execute("DELETE FROM indexed_files WHERE path = ?", (rp,))

        if files_indexed > 0 or removed_paths or removed_empty > 0:
            self._invalidate_vector_cache()

        if files_indexed > 0 or removed_paths:
            self._notify_change_hooks(
                {
                    "event_type": "root_indexed",
                    "root_path": root_str,
                    "kind": clean_kind,
                    "files_indexed": files_indexed,
                    "files_removed": len(removed_paths),
                    "chunks_indexed": chunks_indexed,
                    "indexed_files": indexed_file_paths[:50],
                    "removed_files": removed_paths[:50],
                    "status": "completed",
                }
            )

        # Ensure folder is tracked in knowledge_folders (skip when covered by an existing parent root)
        if not is_subpath:
            now_iso = _utc_now_iso()
            with self._write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO knowledge_folders (path, label, kind, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (storage_root_str, Path(storage_root_str).name or storage_root_str, clean_kind, now_iso),
                )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        summary = {
            "root_path": root_str,
            "kind": clean_kind,
            "files_scanned": len(files_on_disk),
            "files_indexed": files_indexed,
            "files_skipped": files_skipped,
            "files_removed": len(removed_paths),
            "chunks_indexed": chunks_indexed,
            "elapsed_ms": elapsed_ms,
        }
        self._emit_progress(bus, {**summary, "status": "completed"})
        return summary

    def index_file(
        self,
        file_path: Path | str,
        *,
        kind: str = "docs",
        root_path: Path | str | None = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Incrementally index, skip (unchanged mtime/size), or remove a single file."""
        clean_kind = "workspace" if str(kind or "docs").strip().lower() == "workspace" else "docs"
        fp = Path(file_path).resolve()
        fp_str = str(fp)
        root_str = str(Path(root_path).resolve()) if root_path is not None else str(fp.parent)
        t0 = time.perf_counter()

        with self._lock:
            conn = self._require_conn()
            storage_root_str, is_subpath = self._resolve_covering_root(conn, Path(root_str), clean_kind)
            prev_row = conn.execute(
                "SELECT mtime_ns, size_bytes, chunk_count FROM indexed_files WHERE path = ?",
                (fp_str,),
            ).fetchone()

        if not fp.exists() or not fp.is_file():
            if prev_row is not None:
                with self._write_tx() as conn:
                    conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
                    conn.execute("DELETE FROM indexed_files WHERE path = ?", (fp_str,))
                self._invalidate_vector_cache()
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                summary = {
                    "file_path": fp_str,
                    "root_path": root_str,
                    "kind": clean_kind,
                    "status": "removed",
                    "indexed": False,
                    "skipped": False,
                    "removed": True,
                    "chunks_indexed": 0,
                    "elapsed_ms": elapsed_ms,
                }
                self._emit_progress(bus, summary)
                self._notify_change_hooks(
                    {
                        "event_type": "file_removed",
                        "file_path": fp_str,
                        "root_path": root_str,
                        "kind": clean_kind,
                        "chunks_indexed": 0,
                        "status": "removed",
                    }
                )
                return summary
            return {
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "status": "missing",
                "indexed": False,
                "skipped": True,
                "removed": False,
                "chunks_indexed": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        try:
            st = fp.stat()
        except OSError:
            return {
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "status": "skipped",
                "indexed": False,
                "skipped": True,
                "removed": False,
                "chunks_indexed": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if (
            fp.name.lower() in SKIP_FILE_NAMES
            or fp.name.startswith("~$")
            or fp.suffix.lower() not in SUPPORTED_EXTS
            or st.st_size > MAX_FILE_BYTES
        ):
            if prev_row is not None:
                with self._write_tx() as conn:
                    conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
                    conn.execute("DELETE FROM indexed_files WHERE path = ?", (fp_str,))
                self._invalidate_vector_cache()
            return {
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "status": "skipped",
                "indexed": False,
                "skipped": True,
                "removed": False,
                "chunks_indexed": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if prev_row is not None and (int(prev_row["mtime_ns"]), int(prev_row["size_bytes"])) == (
            int(st.st_mtime_ns),
            int(st.st_size),
        ):
            return {
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "status": "skipped",
                "indexed": False,
                "skipped": True,
                "removed": False,
                "chunks_indexed": int(prev_row["chunk_count"] or 0),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        raw_chunks = chunk_file(fp)
        if not raw_chunks:
            if prev_row is not None:
                with self._write_tx() as conn:
                    conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
                    conn.execute("DELETE FROM indexed_files WHERE path = ?", (fp_str,))
                self._invalidate_vector_cache()
            return {
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "status": "skipped",
                "indexed": False,
                "skipped": True,
                "removed": False,
                "chunks_indexed": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        texts = [_build_chunk_embed_text(fp_str, c, root_path=storage_root_str) for c in raw_chunks]
        vectors = self._embedder.embed_batch(texts) if texts else []
        now_iso = _utc_now_iso()
        root_label = Path(storage_root_str).name or storage_root_str

        with self._write_tx() as conn:
            conn.execute("DELETE FROM knowledge_chunks WHERE file_path = ?", (fp_str,))
            for ch, vec in zip(raw_chunks, vectors):
                cur = conn.execute(
                    """
                    INSERT INTO knowledge_chunks (
                        file_path, root_path, scope, kind, symbol, start_line, end_line, content, embedding
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fp_str,
                        storage_root_str,
                        clean_kind,
                        ch.kind,
                        ch.symbol,
                        int(ch.start_line),
                        int(ch.end_line),
                        ch.content,
                        _pack_vec(vec),
                    ),
                )
                cid = int(cur.lastrowid)
                fts_content, fts_symbol, fts_path = _build_fts_fields(
                    fp_str, ch.symbol, ch.content, root_path=storage_root_str
                )
                conn.execute("DELETE FROM knowledge_chunks_fts WHERE rowid = ?", (cid,))
                conn.execute(
                    "INSERT INTO knowledge_chunks_fts(rowid, content, symbol, file_path) VALUES (?, ?, ?, ?)",
                    (cid, fts_content, fts_symbol, fts_path),
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO indexed_files (
                    path, root_path, mtime_ns, size_bytes, chunk_count, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (fp_str, storage_root_str, int(st.st_mtime_ns), int(st.st_size), len(raw_chunks), now_iso),
            )
            if not is_subpath:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO knowledge_folders (path, label, kind, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (storage_root_str, root_label, clean_kind, now_iso),
                )

        self._invalidate_vector_cache()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        summary = {
            "file_path": fp_str,
            "root_path": root_str,
            "kind": clean_kind,
            "status": "indexed",
            "indexed": True,
            "skipped": False,
            "removed": False,
            "chunks_indexed": len(raw_chunks),
            "elapsed_ms": elapsed_ms,
        }
        self._emit_progress(bus, summary)
        self._notify_change_hooks(
            {
                "event_type": "file_indexed",
                "file_path": fp_str,
                "root_path": root_str,
                "kind": clean_kind,
                "chunks_indexed": len(raw_chunks),
                "status": "indexed",
            }
        )
        return summary

    async def index_file_async(
        self,
        file_path: Path | str,
        *,
        kind: str = "docs",
        root_path: Path | str | None = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.index_file, file_path, kind=kind, root_path=root_path, bus=bus)

    async def index_root_async(
        self,
        root_path: Path | str,
        *,
        kind: str = "workspace",
        bus: Any = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.index_root, root_path, kind=kind, bus=bus)

    def prewarm_files(
        self,
        file_paths: Sequence[Path | str],
        *,
        root_path: Path | str | None = None,
        kind: str = "workspace",
        warm_vector_cache: bool = True,
        max_files: int = 12,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Incrementally index predicted files via `index_file` and warm vector caches."""
        clean_kind = "workspace" if str(kind or "workspace").strip().lower() == "workspace" else "docs"
        eff_max = max(1, min(64, int(max_files)))
        t0 = time.perf_counter()

        unique_paths: list[Path] = []
        seen: set[str] = set()
        for raw in file_paths:
            if not raw:
                continue
            p = Path(raw).resolve()
            key = os.path.normcase(str(p))
            if key not in seen:
                seen.add(key)
                unique_paths.append(p)
                if len(unique_paths) >= eff_max:
                    break

        root_str = str(Path(root_path).resolve()) if root_path else (str(unique_paths[0].parent) if unique_paths else "")
        files_indexed = files_skipped = files_missing = chunks_ready = 0
        warmed_files: list[str] = []

        for fp in unique_paths:
            res = self.index_file(fp, kind=clean_kind, root_path=root_str or fp.parent, bus=bus)
            if res.get("status") == "missing":
                files_missing += 1
            elif res.get("indexed"):
                files_indexed += 1
            elif res.get("skipped"):
                files_skipped += 1
            c_cnt = int(res.get("chunks_indexed") or 0)
            if c_cnt > 0:
                chunks_ready += c_cnt
                warmed_files.append(str(res["file_path"]))

        vector_cache_warmed = False
        if warm_vector_cache and chunks_ready > 0:
            expected_dim = int(getattr(self._embedder, "dim", 256))
            with self._lock:
                conn = self._require_conn()
                where_sql = "WHERE c.scope = ? AND c.root_path = ?" if root_str else "WHERE c.scope = ?"
                where_params: list[Any] = [clean_kind, root_str] if root_str else [clean_kind]
                self._get_vector_cache_entry(
                    conn,
                    cache_key=(clean_kind, root_str),
                    plain_where_sql=where_sql,
                    where_params=where_params,
                    expected_dim=expected_dim,
                )
                if root_str:
                    self._get_vector_cache_entry(
                        conn,
                        cache_key=("all", root_str),
                        plain_where_sql="WHERE (c.scope = 'docs' OR c.root_path = ?)",
                        where_params=[root_str],
                        expected_dim=expected_dim,
                    )
            vector_cache_warmed = True

        return {
            "root_path": root_str,
            "kind": clean_kind,
            "files_requested": len(unique_paths),
            "files_indexed": files_indexed,
            "files_skipped": files_skipped,
            "files_missing": files_missing,
            "chunks_ready": chunks_ready,
            "warmed_files": warmed_files,
            "vector_cache_warmed": vector_cache_warmed,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def add_folder(
        self,
        path: Path | str,
        label: str = "",
        kind: str = "docs",
        *,
        auto_index: bool = True,
        bus: Any = None,
    ) -> dict[str, Any]:
        clean_kind = "workspace" if str(kind or "docs").strip().lower() == "workspace" else "docs"
        resolved = Path(path).resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Folder does not exist: {resolved}")
        path_str = str(resolved)
        clean_label = str(label or resolved.name or path_str).strip()[:120]
        now_iso = _utc_now_iso()
        covered_parent: dict[str, Any] | None = None
        removed_children = False
        with self._write_tx() as conn:
            existing_rows = conn.execute(
                "SELECT id, path, label, kind, created_at FROM knowledge_folders WHERE kind = ?",
                (clean_kind,),
            ).fetchall()
            subsumed_paths: list[tuple[int, str]] = []
            for ex in existing_rows:
                ex_p = Path(str(ex["path"])).resolve()
                if ex_p == resolved:
                    continue
                if resolved.is_relative_to(ex_p):
                    covered_parent = {
                        "id": int(ex["id"]),
                        "path": str(ex["path"]),
                        "label": str(ex["label"]),
                        "kind": str(ex["kind"]),
                        "created_at": str(ex["created_at"]),
                        "covered_by_parent": True,
                    }
                    break
                if ex_p.is_relative_to(resolved):
                    subsumed_paths.append((int(ex["id"]), str(ex["path"])))
            if covered_parent is None:
                for child_id, child_path in subsumed_paths:
                    conn.execute("DELETE FROM knowledge_chunks WHERE root_path = ?", (child_path,))
                    conn.execute("DELETE FROM indexed_files WHERE root_path = ?", (child_path,))
                    conn.execute("DELETE FROM knowledge_folders WHERE id = ?", (child_id,))
                    removed_children = True
                conn.execute(
                    """
                    INSERT INTO knowledge_folders (path, label, kind, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET label = excluded.label, kind = excluded.kind
                    """,
                    (path_str, clean_label, clean_kind, now_iso),
                )
                row = conn.execute("SELECT * FROM knowledge_folders WHERE path = ?", (path_str,)).fetchone()
            else:
                row = None
        if covered_parent is not None:
            return covered_parent
        if removed_children:
            self._invalidate_vector_cache()
        assert row is not None
        out = {
            "id": int(row["id"]),
            "path": str(row["path"]),
            "label": str(row["label"]),
            "kind": str(row["kind"]),
            "created_at": str(row["created_at"]),
        }
        if auto_index:
            out["index_stats"] = self.index_root(resolved, kind=clean_kind, bus=bus)
        return out

    def remove_folder(self, path_or_id: int | str | Path) -> bool:
        with self._write_tx() as conn:
            row = None
            if isinstance(path_or_id, int) and not isinstance(path_or_id, bool):
                row = conn.execute("SELECT id, path FROM knowledge_folders WHERE id = ?", (path_or_id,)).fetchone()
            else:
                raw_s = str(path_or_id or "").strip()
                if raw_s.isdigit():
                    row = conn.execute("SELECT id, path FROM knowledge_folders WHERE id = ?", (int(raw_s),)).fetchone()
                if row is None and raw_s:
                    norm_s = _norm_path(raw_s)
                    row = conn.execute(
                        "SELECT id, path FROM knowledge_folders WHERE path = ? OR path = ?",
                        (norm_s, raw_s),
                    ).fetchone()
            if row is None:
                return False
            folder_id = int(row["id"])
            folder_path = str(row["path"])
            conn.execute("DELETE FROM knowledge_chunks WHERE root_path = ?", (folder_path,))
            conn.execute("DELETE FROM indexed_files WHERE root_path = ?", (folder_path,))
            cur = conn.execute("DELETE FROM knowledge_folders WHERE id = ?", (folder_id,))
            removed = cur.rowcount > 0
        if removed:
            self._invalidate_vector_cache()
        return removed

    def list_folders(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT f.id, f.path, f.label, f.kind, f.created_at,
                       (SELECT COUNT(*) FROM indexed_files i WHERE i.root_path = f.path) AS file_count,
                       (SELECT COUNT(*) FROM knowledge_chunks c WHERE c.root_path = f.path) AS chunk_count
                FROM knowledge_folders f
                ORDER BY f.kind DESC, f.id ASC
                """
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "path": str(r["path"]),
                "label": str(r["label"]),
                "kind": str(r["kind"]),
                "created_at": str(r["created_at"]),
                "file_count": int(r["file_count"] or 0),
                "chunk_count": int(r["chunk_count"] or 0),
            }
            for r in rows
        ]

    def get_status(self) -> dict[str, Any]:
        folders = self.list_folders()
        with self._lock:
            conn = self._require_conn()
            total_files = int(conn.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0])
            total_chunks = int(conn.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()[0])
        return {
            "db_path": str(self.db_path),
            "embedder": getattr(self._embedder, "name", type(self._embedder).__name__),
            "embedder_dim": int(getattr(self._embedder, "dim", 256)),
            "total_folders": len(folders),
            "total_files": total_files,
            "total_chunks": total_chunks,
            "folders": folders,
        }

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        workspace_path: Path | str | None = None,
        top_k: int = 10,
        max_per_file: int = 3,
    ) -> list[dict[str, Any]]:
        """Hybrid weighted FTS5 BM25 + vectorized cosine RRF search with code-identifier expansion and diversity."""
        raw_q = str(query or "").strip()
        eff_k = max(1, min(50, int(top_k)))
        eff_max_per_file = int(max_per_file)
        if not raw_q:
            return []

        clean_q, tokens = extract_retrieval_query(raw_q)
        expanded_tokens = _expand_code_tokens(tokens or [raw_q], max_tokens=24, drop_stopwords=True)
        embed_parts = list(dict.fromkeys([clean_q or raw_q, *expanded_tokens]))
        q_vec = self._embedder.embed(" ".join(embed_parts))
        q_norm_sq = sum(float(v) * float(v) for v in q_vec)
        has_q_vec = bool(q_vec) and math.isfinite(q_norm_sq) and q_norm_sq > 1e-12

        orig_fts_tokens = list(dict.fromkeys(s for s in (t.replace('"', "").strip() for t in tokens) if s))
        atomic_expanded = [
            s
            for s in (t.replace('"', "").strip() for t in expanded_tokens)
            if s and "_" not in s and "." not in s and "/" not in s and "\\" not in s
        ]
        if len(orig_fts_tokens) >= 2:
            or_fts_tokens = list(dict.fromkeys([*orig_fts_tokens, *(t.replace('"', "").strip() for t in expanded_tokens)]))
        else:
            or_fts_tokens = list(orig_fts_tokens)
        or_fts_tokens = [t for t in or_fts_tokens if t][:24]

        eff_scope = str(scope or "all").strip().lower()
        where_clauses: list[str] = []
        where_params: list[Any] = []
        ws_norm = ""
        if eff_scope in ("workspace", "docs"):
            where_clauses.append("c.scope = ?")
            where_params.append(eff_scope)
        if workspace_path:
            ws_norm = _norm_path(workspace_path)
            if eff_scope == "workspace":
                where_clauses.append("c.root_path = ?")
                where_params.append(ws_norm)
            elif eff_scope == "all":
                where_clauses.append("(c.scope = 'docs' OR c.root_path = ?)")
                where_params.append(ws_norm)

        where_sql = f"AND {' AND '.join(where_clauses)}" if where_clauses else ""
        plain_where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        cache_root = "" if eff_scope == "docs" else (ws_norm if workspace_path else "")
        cache_key = (eff_scope, cache_root)

        fts_ranks: dict[int, int] = {}
        vec_ranks: dict[int, int] = {}

        with self._lock:
            conn = self._require_conn()

            # 1. Multi-tier weighted FTS5 BM25 ranking (content=1.0, symbol=3.0, file_path=2.0)
            if or_fts_tokens:
                fts_pool = max(eff_k * 8, 60)
                fts_sql = (
                    f"SELECT c.id, bm25(knowledge_chunks_fts, 1.0, 3.0, 2.0) AS bm25_score "
                    f"FROM knowledge_chunks_fts "
                    f"JOIN knowledge_chunks c ON c.id = knowledge_chunks_fts.rowid "
                    f"WHERE knowledge_chunks_fts MATCH ? {where_sql} "
                    f"ORDER BY bm25_score ASC, c.id DESC LIMIT ?"
                )
                ordered_fts: list[int] = []
                and_exprs: list[str] = []
                if len(orig_fts_tokens) >= 2:
                    and_exprs.append(" AND ".join(f'"{t}"' for t in orig_fts_tokens[:6]))
                if len(atomic_expanded) >= 2:
                    atomic_and = " AND ".join(f'"{t}"' for t in atomic_expanded[:6])
                    if atomic_and not in and_exprs:
                        and_exprs.append(atomic_and)
                for and_expr in and_exprs:
                    try:
                        for r in conn.execute(fts_sql, [and_expr, *where_params, fts_pool]).fetchall():
                            cid = int(r["id"])
                            if cid not in fts_ranks:
                                ordered_fts.append(cid)
                                fts_ranks[cid] = len(ordered_fts)
                    except sqlite3.OperationalError:
                        pass
                or_expr = " OR ".join(f'"{t}"' for t in or_fts_tokens)
                try:
                    for r in conn.execute(fts_sql, [or_expr, *where_params, fts_pool]).fetchall():
                        cid = int(r["id"])
                        if cid not in fts_ranks:
                            ordered_fts.append(cid)
                            fts_ranks[cid] = len(ordered_fts)
                except sqlite3.OperationalError:
                    pass

            # 2. Vectorized matrix cosine scoring via write-invalidated cache
            if has_q_vec:
                entry = self._get_vector_cache_entry(
                    conn,
                    cache_key=cache_key,
                    plain_where_sql=plain_where_sql,
                    where_params=where_params,
                    expected_dim=len(q_vec),
                )
                scored_vec: list[tuple[float, int]] = []
                if entry.chunk_ids:
                    if entry.is_numpy and _np is not None:
                        q_arr = _np.asarray(q_vec, dtype=_np.float32)
                        sims = entry.matrix @ q_arr
                        cand_indices = _np.flatnonzero(_np.isfinite(sims) & (sims >= 0.10))
                        for idx_arr in cand_indices:
                            i = int(idx_arr)
                            cid = entry.chunk_ids[i]
                            sim = float(sims[i])
                            min_sim = 0.10 if cid in fts_ranks else 0.22
                            if sim >= min_sim:
                                scored_vec.append((sim, cid))
                    else:
                        for cid, arr_f in zip(entry.chunk_ids, entry.matrix):
                            sim = float(sum(a * b for a, b in zip(q_vec, arr_f)))
                            min_sim = 0.10 if cid in fts_ranks else 0.22
                            if math.isfinite(sim) and sim >= min_sim:
                                scored_vec.append((sim, cid))
                scored_vec.sort(key=lambda x: (x[0], x[1]), reverse=True)
                for rank_i, (_sim, cid) in enumerate(scored_vec[: max(eff_k * 10, 80)], start=1):
                    vec_ranks[cid] = rank_i

            candidate_ids = list(dict.fromkeys([*fts_ranks.keys(), *vec_ranks.keys()]))
            if not candidate_ids:
                return []

            placeholders = ",".join("?" for _ in candidate_ids)
            chunk_rows = conn.execute(
                f"SELECT id, file_path, root_path, scope, kind, symbol, start_line, end_line, content "
                f"FROM knowledge_chunks WHERE id IN ({placeholders})",
                candidate_ids,
            ).fetchall()

        raw_q_low = raw_q.casefold()
        raw_q_alnum = _ALNUM_RE.sub("", raw_q_low)
        orig_tokens_low = {t.casefold() for t in tokens}
        slash_tokens_low = [t.replace("\\", "/").casefold() for t in tokens if "/" in t or "\\" in t]
        query_atomic = {t for t in expanded_tokens if "_" not in t and "." not in t and "/" not in t and "\\" not in t}
        if not query_atomic:
            query_atomic = orig_tokens_low
        q_atomic_count = max(1, len(query_atomic))

        max_rrf = 2.0 / (RRF_K + 1.0)
        scored_out: list[tuple[float, dict[str, Any]]] = []
        for r in chunk_rows:
            cid = int(r["id"])
            fr = fts_ranks.get(cid)
            vr = vec_ranks.get(cid)
            rrf_raw = (1.0 / (RRF_K + fr) if fr is not None else 0.0) + (1.0 / (RRF_K + vr) if vr is not None else 0.0)
            rrf_norm = rrf_raw / max_rrf if max_rrf > 0 else 0.0

            sym = str(r["symbol"] or "")
            clean_sym = _SYM_SUFFIX_RE.sub("", sym).strip()
            clean_sym_low = clean_sym.casefold()
            leaf_sym_low = clean_sym_low.rsplit(".", 1)[-1] if clean_sym_low else ""
            sym_boost = 0.0
            if clean_sym_low:
                sym_alnum = _ALNUM_RE.sub("", clean_sym_low)
                leaf_alnum = _ALNUM_RE.sub("", leaf_sym_low)
                is_exact_sym = (
                    clean_sym_low == raw_q_low
                    or leaf_sym_low == raw_q_low
                    or (len(clean_sym_low) >= 3 and clean_sym_low in orig_tokens_low)
                    or (len(leaf_sym_low) >= 3 and leaf_sym_low in orig_tokens_low)
                    or (len(raw_q_alnum) >= 4 and (sym_alnum == raw_q_alnum or leaf_alnum == raw_q_alnum))
                )
                if is_exact_sym:
                    sym_boost = 0.35
                else:
                    sym_tokens = set(_expand_code_tokens(clean_sym, max_tokens=24, drop_stopwords=True))
                    matched_sym = query_atomic & sym_tokens
                    if matched_sym:
                        q_cov = len(matched_sym) / q_atomic_count
                        sym_atomic = {t for t in sym_tokens if "_" not in t and "." not in t and "/" not in t} or sym_tokens
                        s_cov = len(matched_sym) / max(1, len(sym_atomic))
                        sym_boost = min(0.26, 0.22 * q_cov + 0.04 * s_cov)

            fp_str = str(r["file_path"] or "")
            root_str_row = str(r["root_path"] or "")
            rel_hint = _relative_path_hint(fp_str, root_str_row or None).replace("\\", "/").casefold()
            basename_low = rel_hint.rsplit("/", 1)[-1] if rel_hint else ""
            stem_low = basename_low.rsplit(".", 1)[0] if "." in basename_low else basename_low
            path_boost = 0.0
            if rel_hint:
                is_exact_path = (
                    basename_low == raw_q_low
                    or basename_low in orig_tokens_low
                    or (len(stem_low) >= 3 and (stem_low == raw_q_low or stem_low in orig_tokens_low))
                    or any(rel_hint.endswith(st_tok) for st_tok in slash_tokens_low)
                )
                if is_exact_path:
                    path_boost = 0.20
                else:
                    base_tokens = set(_expand_code_tokens(basename_low, max_tokens=16, drop_stopwords=True))
                    rel_tokens = set(_expand_code_tokens(rel_hint, max_tokens=24, drop_stopwords=True))
                    base_cov = len(query_atomic & base_tokens) / q_atomic_count if base_tokens else 0.0
                    rel_cov = len(query_atomic & rel_tokens) / q_atomic_count if rel_tokens else 0.0
                    path_boost = min(0.14, max(0.12 * base_cov, 0.06 * rel_cov))

            score = round(rrf_norm + sym_boost + path_boost, 5)
            content = str(r["content"] or "")
            snippet = content if len(content) <= 500 else (content[:497].rstrip() + "...")
            scored_out.append(
                (
                    score,
                    {
                        "id": cid,
                        "file_path": fp_str,
                        "root_path": str(r["root_path"]),
                        "scope": str(r["scope"]),
                        "kind": str(r["kind"]),
                        "symbol": sym,
                        "start_line": int(r["start_line"]),
                        "end_line": int(r["end_line"]),
                        "content": content,
                        "snippet": snippet,
                        "score": score,
                        "fts_rank": fr,
                        "vec_rank": vr,
                    },
                )
            )

        scored_out.sort(key=lambda item: (item[0], -item[1]["id"]), reverse=True)

        # 3. Per-file diversity cap & overlapping line-range deduplication
        results: list[dict[str, Any]] = []
        per_file_counts: dict[str, int] = {}
        accepted_ranges: dict[str, list[tuple[int, int]]] = {}
        for _score, item in scored_out:
            fp_key = os.path.normcase(str(item["file_path"]))
            if eff_max_per_file > 0 and per_file_counts.get(fp_key, 0) >= eff_max_per_file:
                continue
            sl = int(item["start_line"])
            el = int(item["end_line"])
            overlaps = False
            for ps, pe in accepted_ranges.get(fp_key, ()):
                overlap = max(0, min(el, pe) - max(sl, ps) + 1)
                min_span = max(1, min(el - sl + 1, pe - ps + 1))
                if (overlap / min_span) >= 0.5:
                    overlaps = True
                    break
            if overlaps:
                continue
            results.append(item)
            per_file_counts[fp_key] = per_file_counts.get(fp_key, 0) + 1
            accepted_ranges.setdefault(fp_key, []).append((sl, el))
            if len(results) >= eff_k:
                break
        return results
