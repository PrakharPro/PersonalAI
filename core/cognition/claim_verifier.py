"""Pre-answer claim & code-fact falsifier.

Parses inline backtick path, line, and AST symbol citations from draft answers
and verifies them against ``repo_root`` via ``pathlib`` + ``ast``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from core.synapses import code_graph_claim_synapse

_FENCED_RE = re.compile(r"```[\s\S]*?```")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_URL_RE = re.compile(r"^(?:https?|wss?|file|ftp)://", re.IGNORECASE)
_DRIVE_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\|//)")
_PATH_LINE_HASH_RE = re.compile(r"^(.+?)#L(\d+)(?:-L?(\d+))?$", re.IGNORECASE)
_PATH_SYM_DOUBLE_RE = re.compile(r"^(.+?)::([A-Za-z_][A-Za-z0-9_.]*)(?:\(\))?$")
_PATH_LINE_COLON_RE = re.compile(r"^(.+?):(\d+)(?:-(\d+))?$")
_PATH_SYM_COLON_RE = re.compile(r"^(.+?):([A-Za-z_][A-Za-z0-9_.]*)(?:\(\))?$")
_DOTTED_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?:\(\))?$")
_CONTEXT_SYM_RE = re.compile(
    r"\b(?:function|def|class|method|symbol)\s+`([A-Za-z_][A-Za-z0-9_.]*)(?:\(\))?`",
    re.IGNORECASE,
)
_MIME_PREFIXES = frozenset({"application", "text", "image", "audio", "video", "multipart", "font"})
_CODE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".toml", ".yaml", ".yml",
    ".md", ".sql", ".html", ".css", ".txt", ".cfg", ".ini", ".sh", ".ps1", ".bat",
})


@dataclass(frozen=True, slots=True)
class ClaimFinding:
    kind: str
    raw: str
    status: str  # "verified" | "falsified"
    path: str = ""
    symbol: str = ""
    line_start: int | None = None
    line_end: int | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "raw": self.raw, "status": self.status,
            "path": self.path, "symbol": self.symbol,
            "line_start": self.line_start, "line_end": self.line_end, "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ClaimVerificationReport:
    repo_root: str
    checked_count: int
    verified: tuple[ClaimFinding, ...]
    falsified: tuple[ClaimFinding, ...]
    passed: bool
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root, "checked_count": self.checked_count,
            "verified": [f.to_dict() for f in self.verified],
            "falsified": [f.to_dict() for f in self.falsified],
            "passed": self.passed, "summary": self.summary,
        }


def _resolve_repo_path(repo_root: Path, raw_path: str) -> tuple[Path | None, str, str | None]:
    raw = str(raw_path or "").strip()
    if "\x00" in raw:
        return None, raw, "Path contains NUL byte."
    norm = raw.replace("\\", "/")
    if _DRIVE_OR_UNC_RE.match(raw) or _DRIVE_OR_UNC_RE.match(norm) or norm.startswith("/"):
        return None, norm, "Path escapes repo_root (absolute path not allowed)."
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return None, raw, "Empty path reference."
    try:
        resolved = (repo_root / norm).resolve(strict=False)
    except (OSError, ValueError) as exc:
        return None, norm, f"Invalid path syntax: {exc}"
    if resolved != repo_root and not resolved.is_relative_to(repo_root):
        return None, norm, "Path escapes repo_root via traversal."
    return resolved, norm, None


def _extract_python_symbols(
    file_path: Path, cache: dict[Path, tuple[set[str], set[str]]]
) -> tuple[set[str], set[str]]:
    if file_path in cache:
        return cache[file_path]
    symbols: set[str] = set()
    classes: set[str] = set()
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"), filename=str(file_path))
    except (OSError, SyntaxError, ValueError):
        cache[file_path] = (symbols, classes)
        return symbols, classes

    def _visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                classes.add(node.name)
                qual = f"{prefix}{node.name}"
                symbols.update((qual, node.name))
                _visit(node.body, f"{qual}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.add(f"{prefix}{node.name}")
                if not prefix:
                    symbols.add(node.name)
            elif isinstance(node, ast.Assign):
                symbols.update(f"{prefix}{t.id}" for t in node.targets if isinstance(t, ast.Name))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                symbols.add(f"{prefix}{node.target.id}")
            elif isinstance(node, ast.Import):
                symbols.update(f"{prefix}{a.asname or a.name.split('.')[0]}" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                symbols.update(f"{prefix}{a.asname or a.name}" for a in node.names if a.name != "*")

    _visit(tree.body, "")
    cache[file_path] = (symbols, classes)
    return symbols, classes


def _should_skip_token(token: str) -> bool:
    if not token or len(token) > 200 or any(c.isspace() for c in token) or "*" in token or "?" in token:
        return True
    if _URL_RE.match(token):
        return True
    if "/" in token and "\\" not in token and token.count("/") == 1:
        head, tail = token.split("/", 1)
        if head.lower() in _MIME_PREFIXES and "." not in tail and not head.startswith("."):
            return True
    return False


def _is_path_like(norm: str) -> bool:
    return bool(
        _DRIVE_OR_UNC_RE.match(norm)
        or norm.startswith(("/", "./"))
        or norm == ".."
        or norm.startswith("../")
        or "/../" in norm
        or norm.endswith("/..")
        or ("/" in norm and Path(norm).suffix.lower() in _CODE_EXTS)
    )


def _has_path_hint(raw_p: str) -> bool:
    return "/" in raw_p or "\\" in raw_p or Path(raw_p).suffix.lower() in _CODE_EXTS


def verify_draft_claims(draft_text: str, repo_root: str | Path | None = None) -> ClaimVerificationReport:
    """Audit inline backtick path, line, and AST symbol citations against ``repo_root``."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    stripped = _FENCED_RE.sub("", str(draft_text or ""))
    findings: list[ClaimFinding] = []
    seen_keys: set[tuple[str, str]] = set()
    sym_cache: dict[Path, tuple[set[str], set[str]]] = {}
    cited_py: list[Path] = []
    handled: set[str] = set()

    def _rec(f: ClaimFinding) -> None:
        key = (f.kind, f.raw)
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(f)

    def _track_py(p: Path) -> None:
        if p.suffix.lower() == ".py" and p.is_file() and p not in cited_py:
            cited_py.append(p)

    def _check_sym(raw: str, norm_p: str, res: Path, sym: str) -> None:
        if not res.is_file():
            _rec(ClaimFinding("missing_path", raw, "falsified", path=norm_p, symbol=sym, reason="File does not exist."))
            return
        _track_py(res)
        if res.suffix.lower() != ".py":
            _rec(ClaimFinding("path_symbol", raw, "verified", path=norm_p, symbol=sym, reason="File exists."))
            return
        syms, _ = _extract_python_symbols(res, sym_cache)
        if sym in syms:
            _rec(ClaimFinding("path_symbol", raw, "verified", path=norm_p, symbol=sym, reason="AST symbol verified."))
        else:
            _rec(ClaimFinding("missing_symbol", raw, "falsified", path=norm_p, symbol=sym, reason=f"Symbol '{sym}' not found in {norm_p}."))

    def _check_line(raw: str, norm_p: str, res: Path, s: int, e: int | None) -> None:
        if not res.is_file():
            _rec(ClaimFinding("missing_path", raw, "falsified", path=norm_p, line_start=s, line_end=e, reason="File does not exist."))
            return
        _track_py(res)
        try:
            total = len(res.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            total = 0
        if s < 1 or s > total or (e is not None and (e < s or e > total)):
            _rec(ClaimFinding("invalid_line", raw, "falsified", path=norm_p, line_start=s, line_end=e, reason=f"Line ref out of bounds (1-{total})."))
        else:
            _rec(ClaimFinding("path_line", raw, "verified", path=norm_p, line_start=s, line_end=e, reason=f"Line ref within 1-{total}."))

    tokens = [m.group(1).strip() for m in _INLINE_TICK_RE.finditer(stripped)]
    for tok in tokens:
        if _should_skip_token(tok):
            continue
        ntok = tok.replace("\\", "/")
        if _DRIVE_OR_UNC_RE.match(tok) or _DRIVE_OR_UNC_RE.match(ntok) or ntok.startswith("/"):
            _, np, err = _resolve_repo_path(root, tok)
            _rec(ClaimFinding("path_escape", tok, "falsified", path=np, reason=err or "Absolute path escapes repo_root."))
            handled.add(tok)
            continue

        matched_ref = False
        for regex, mode in (
            (_PATH_LINE_HASH_RE, "line"), (_PATH_SYM_DOUBLE_RE, "sym"),
            (_PATH_LINE_COLON_RE, "line"), (_PATH_SYM_COLON_RE, "sym"),
        ):
            m = regex.match(tok)
            if not m or (mode != "sym" or regex is not _PATH_SYM_DOUBLE_RE) and not _has_path_hint(m.group(1)):
                continue
            res, np, err = _resolve_repo_path(root, m.group(1))
            if err or res is None:
                sym = m.group(2) if mode == "sym" else ""
                _rec(ClaimFinding("path_escape", tok, "falsified", path=np, symbol=sym, reason=err or "Path escapes repo_root."))
            elif mode == "line":
                _check_line(tok, np, res, int(m.group(2)), int(m.group(3)) if m.group(3) else None)
            else:
                _check_sym(tok, np, res, m.group(2))
            handled.add(tok)
            matched_ref = True
            break
        if matched_ref:
            continue

        if _is_path_like(ntok):
            res, np, err = _resolve_repo_path(root, tok)
            if err or res is None:
                _rec(ClaimFinding("path_escape", tok, "falsified", path=np, reason=err or "Path escapes repo_root."))
            elif res.is_file() or res.is_dir():
                _track_py(res)
                _rec(ClaimFinding("path", tok, "verified", path=np, reason="Path exists inside repo_root."))
            else:
                _rec(ClaimFinding("missing_path", tok, "falsified", path=np, reason="Path does not exist."))
            handled.add(tok)
            continue

        mdot = _DOTTED_RE.match(tok)
        if mdot and (parts := mdot.group(1).split(".")) and (root / parts[0]).is_dir():
            mod_file: Path | None = None
            mod_idx = 0
            for idx in range(len(parts), 0, -1):
                py_c = root.joinpath(*parts[:idx]).with_suffix(".py")
                init_c = root.joinpath(*parts[:idx], "__init__.py")
                if py_c.is_file():
                    mod_file, mod_idx = py_c, idx
                    break
                if init_c.is_file():
                    mod_file, mod_idx = init_c, idx
                    break
            if mod_file is None:
                _rec(ClaimFinding("missing_module", tok, "falsified", path="/".join(parts), reason="Dotted module not found."))
            else:
                rel_m = mod_file.relative_to(root).as_posix()
                _track_py(mod_file)
                rem = ".".join(parts[mod_idx:])
                if not rem:
                    _rec(ClaimFinding("module_path", tok, "verified", path=rel_m, reason="Module file exists."))
                else:
                    syms, _ = _extract_python_symbols(mod_file, sym_cache)
                    if rem in syms:
                        _rec(ClaimFinding("dotted_symbol", tok, "verified", path=rel_m, symbol=rem, reason="AST symbol verified."))
                    elif mod_file.name == "__init__.py" and parts[mod_idx] not in syms:
                        _rec(ClaimFinding("missing_module", tok, "falsified", path="/".join(parts[: mod_idx + 1]), reason=f"Module '{'.'.join(parts[:mod_idx + 1])}' not found."))
                    else:
                        _rec(ClaimFinding("missing_symbol", tok, "falsified", path=rel_m, symbol=rem, reason=f"Symbol '{rem}' not found in {rel_m}."))
            handled.add(tok)

    if cited_py:
        cited_syms: set[str] = set()
        cited_classes: set[str] = set()
        for pyf in cited_py:
            s, c = _extract_python_symbols(pyf, sym_cache)
            cited_syms |= s
            cited_classes |= c
        for mctx in _CONTEXT_SYM_RE.finditer(stripped):
            sym = mctx.group(1)
            if sym in cited_syms:
                _rec(ClaimFinding("context_symbol", sym, "verified", symbol=sym, reason="Symbol found in cited Python files."))
            else:
                _rec(ClaimFinding("missing_symbol", sym, "falsified", symbol=sym, reason=f"Symbol '{sym}' not found in cited Python files."))
        for tok in tokens:
            if tok in handled:
                continue
            mdot = _DOTTED_RE.match(tok)
            if mdot and (sym := mdot.group(1)).split(".", 1)[0] in cited_classes:
                if sym in cited_syms:
                    _rec(ClaimFinding("class_member", tok, "verified", symbol=sym, reason="Class member verified."))
                else:
                    _rec(ClaimFinding("missing_symbol", tok, "falsified", symbol=sym, reason=f"Member '{sym}' not found on class."))

    for reach_finding in code_graph_claim_synapse.check_claim_symbol_reachability(
        stripped,
        root,
        verified_findings=tuple(f for f in findings if f.status == "verified"),
    ):
        _rec(reach_finding)

    verified = tuple(f for f in findings if f.status == "verified")
    falsified = tuple(f for f in findings if f.status == "falsified")
    passed = not falsified
    summary = (
        f"Verified {len(verified)}/{len(findings)} citation(s); 0 falsified."
        if passed
        else f"Falsified {len(falsified)}/{len(findings)} citation(s) ({len(verified)} verified)."
    )
    return ClaimVerificationReport(str(root), len(findings), verified, falsified, passed, summary)
