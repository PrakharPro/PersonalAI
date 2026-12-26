from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Final

from core.tools.artifact_tools import emit_artifact_to_context, get_artifact_store
from core.tools.lab_bench import LabContainmentError, run_lab_experiment
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import (
    build_subprocess_env,
    hidden_window_creationflags,
    resolve_console_python,
)

logger = logging.getLogger(__name__)

_WORKER_BOOT_SCRIPT: Final[str] = r'''
import ast
import base64
import contextlib
import io
import json
import os
import sys
import traceback

_PROTO_OUT = sys.stdout
_PROTO_IN = sys.stdin

# Pre-configure headless matplotlib backend if installed so plt.show() never blocks
os.environ.setdefault("MPLBACKEND", "Agg")

_ARTIFACTS_BUFFER = []

def publish_artifact(content, *, title="Python Output", kind="html", artifact_id=None, language=""):
    _ARTIFACTS_BUFFER.append({
        "content": str(content),
        "title": str(title),
        "kind": str(kind),
        "artifact_id": str(artifact_id) if artifact_id else None,
        "language": str(language or ""),
    })

_GLOBALS = {
    "__name__": "__main__",
    "__builtins__": __builtins__,
    "publish_artifact": publish_artifact,
}

def _encode_pil_or_fig(val):
    # Check PIL.Image.Image
    try:
        from PIL import Image
        if isinstance(val, Image.Image):
            buf = io.BytesIO()
            img = val.convert("RGB") if val.mode in ("RGBA", "P") else val
            img.save(buf, format="JPEG", quality=88)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        pass
    # Check active matplotlib figures
    if "matplotlib.pyplot" in sys.modules:
        try:
            plt = sys.modules["matplotlib.pyplot"]
            fignums = plt.get_fignums()
            if fignums:
                fig = plt.figure(fignums[-1])
                buf = io.BytesIO()
                fig.savefig(buf, format="png", dpi=140, bbox_inches="tight")
                plt.close("all")
                raw_png = buf.getvalue()
                try:
                    from PIL import Image
                    with Image.open(io.BytesIO(raw_png)) as pimg:
                        jbuf = io.BytesIO()
                        pimg.convert("RGB").save(jbuf, format="JPEG", quality=88)
                        return base64.b64encode(jbuf.getvalue()).decode("ascii")
                except Exception:
                    return base64.b64encode(raw_png).decode("ascii")
        except Exception:
            pass
    return None

def _format_value(val):
    if val is None:
        return ""
    # Auto-render pandas / polars DataFrames cleanly
    cls_name = type(val).__name__
    mod_name = getattr(type(val), "__module__", "")
    if cls_name == "DataFrame" and ("pandas" in mod_name or "polars" in mod_name):
        try:
            if hasattr(val, "to_markdown"):
                return val.to_markdown()
        except Exception:
            pass
    return repr(val)

for raw_line in _PROTO_IN:
    line = raw_line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except Exception as exc:
        _PROTO_OUT.write(json.dumps({"ok": False, "error": f"Invalid RPC JSON: {exc}"}) + "\n")
        _PROTO_OUT.flush()
        continue

    if req.get("op") == "shutdown":
        break
    if req.get("op") == "reset":
        _GLOBALS.clear()
        _GLOBALS.update({
            "__name__": "__main__",
            "__builtins__": __builtins__,
            "publish_artifact": publish_artifact,
        })
        _PROTO_OUT.write(json.dumps({"ok": True, "reset": True}) + "\n")
        _PROTO_OUT.flush()
        continue

    cwd = req.get("cwd")
    if cwd and os.path.isdir(cwd):
        try:
            os.chdir(cwd)
            if not sys.path or sys.path[0] != cwd:
                if cwd in sys.path:
                    sys.path.remove(cwd)
                sys.path.insert(0, cwd)
        except OSError:
            pass

    code = str(req.get("code") or "")
    _ARTIFACTS_BUFFER.clear()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    ok = True
    result_repr = ""
    tb_text = ""
    img_b64 = None

    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            tree = ast.parse(code, filename="<python_exec>", mode="exec")
            last_val = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last_expr = ast.Expression(tree.body.pop().value)
                ast.fix_missing_locations(tree)
                ast.fix_missing_locations(last_expr)
                if tree.body:
                    exec(compile(tree, "<python_exec>", "exec"), _GLOBALS)
                last_val = eval(compile(last_expr, "<python_exec>", "eval"), _GLOBALS)
                if last_val is not None:
                    _GLOBALS["_"] = last_val
            else:
                exec(compile(tree, "<python_exec>", "exec"), _GLOBALS)
            img_b64 = _encode_pil_or_fig(last_val)
            result_repr = _format_value(last_val)
        except BaseException:
            ok = False
            tb_text = traceback.format_exc()
            img_b64 = _encode_pil_or_fig(None)

    resp = {
        "ok": ok,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "result": result_repr,
        "traceback": tb_text,
        "image_b64": img_b64,
        "artifacts": list(_ARTIFACTS_BUFFER),
        "cwd": os.getcwd(),
    }
    _PROTO_OUT.write(json.dumps(resp, ensure_ascii=False) + "\n")
    _PROTO_OUT.flush()
'''


def _kill_process_tree(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                check=False,
                **hidden_window_creationflags(),
            )
            return
        except Exception:
            pass
    try:
        os.kill(pid, 9)
    except OSError:
        pass


def _resolve_workspace_cwd(raw_cwd: Any, ctx: ToolContext) -> Path:
    for candidate in (raw_cwd, getattr(ctx, "active_workspace_path", "")):
        if isinstance(candidate, str) and candidate.strip():
            expanded = Path(os.path.expandvars(os.path.expanduser(candidate.strip()))).resolve(strict=False)
            if expanded.is_dir():
                return expanded
    return Path.cwd().resolve(strict=False)


def _resolve_workspace_python(cwd: Path) -> str:
    """Prefer target workspace `.venv` Python interpreter when available, falling back to Kiri's console Python."""
    candidates = (
        [cwd / ".venv" / "Scripts" / "python.exe", cwd / "venv" / "Scripts" / "python.exe"]
        if sys.platform == "win32"
        else [cwd / ".venv" / "bin" / "python", cwd / "venv" / "bin" / "python"]
    )
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return resolve_console_python()


class _PythonSession:
    def __init__(self, python_exe: str, proc: asyncio.subprocess.Process) -> None:
        self.python_exe = python_exe
        self.proc = proc
        self.lock = asyncio.Lock()
        self.last_used = time.monotonic()

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class PythonInterpreterManager:
    """Manages persistent per-thread stateful Python Code Interpreter subprocesses."""

    def __init__(self) -> None:
        self._sessions: dict[str, _PythonSession] = {}
        self._mgr_lock = asyncio.Lock()

    async def _spawn_session(self, python_exe: str, cwd: Path) -> _PythonSession:
        env = build_subprocess_env({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        proc = await asyncio.create_subprocess_exec(
            python_exe,
            "-u",
            "-c",
            _WORKER_BOOT_SCRIPT,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
            **hidden_window_creationflags(),
        )
        return _PythonSession(python_exe=python_exe, proc=proc)

    async def _get_or_create_session(
        self,
        thread_id: str,
        *,
        python_exe: str,
        cwd: Path,
        reset: bool = False,
    ) -> _PythonSession:
        async with self._mgr_lock:
            existing = self._sessions.get(thread_id)
            if existing is not None:
                if reset or not existing.alive or existing.python_exe != python_exe:
                    self._sessions.pop(thread_id, None)
                    _kill_process_tree(existing.proc.pid)
                else:
                    return existing
            sess = await self._spawn_session(python_exe, cwd)
            self._sessions[thread_id] = sess
            return sess

    async def execute(
        self,
        code: str,
        *,
        thread_id: str,
        cwd: Path,
        timeout_s: float = 60.0,
        reset_session: bool = False,
    ) -> dict[str, Any]:
        python_exe = _resolve_workspace_python(cwd)
        sess = await self._get_or_create_session(
            thread_id,
            python_exe=python_exe,
            cwd=cwd,
            reset=reset_session,
        )
        async with sess.lock:
            if not sess.alive:
                sess = await self._get_or_create_session(
                    thread_id,
                    python_exe=python_exe,
                    cwd=cwd,
                    reset=True,
                )
            assert sess.proc.stdin is not None and sess.proc.stdout is not None
            payload = json.dumps({"op": "exec", "code": code, "cwd": str(cwd)}, ensure_ascii=False) + "\n"
            t0 = time.monotonic()
            try:
                sess.proc.stdin.write(payload.encode("utf-8"))
                await sess.proc.stdin.drain()
                raw_reply = await asyncio.wait_for(sess.proc.stdout.readline(), timeout=timeout_s)
            except TimeoutError:
                async with self._mgr_lock:
                    self._sessions.pop(thread_id, None)
                _kill_process_tree(sess.proc.pid)
                return {
                    "ok": False,
                    "timed_out": True,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "python": python_exe,
                    "error": f"Python execution timed out after {timeout_s:.1f}s (session reset).",
                }
            except Exception as exc:
                async with self._mgr_lock:
                    self._sessions.pop(thread_id, None)
                _kill_process_tree(sess.proc.pid)
                return {
                    "ok": False,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "python": python_exe,
                    "error": f"Interpreter communication error: {exc}",
                }

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            sess.last_used = time.monotonic()
            if not raw_reply:
                err_bytes = b""
                if sess.proc.stderr is not None:
                    try:
                        err_bytes = await asyncio.wait_for(sess.proc.stderr.read(8192), timeout=0.5)
                    except Exception:
                        pass
                async with self._mgr_lock:
                    self._sessions.pop(thread_id, None)
                return {
                    "ok": False,
                    "duration_ms": elapsed_ms,
                    "python": python_exe,
                    "error": "Python worker exited unexpectedly (e.g. sys.exit() or crash).",
                    "stderr": err_bytes.decode("utf-8", errors="replace"),
                }

            parsed = json.loads(raw_reply.decode("utf-8", errors="replace"))
            parsed["duration_ms"] = elapsed_ms
            parsed["python"] = python_exe
            return parsed

    async def shutdown_all(self) -> None:
        async with self._mgr_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            _kill_process_tree(s.proc.pid)


_INTERPRETER_MGR = PythonInterpreterManager()


def get_python_interpreter_manager() -> PythonInterpreterManager:
    return _INTERPRETER_MGR


async def _handle_python_exec(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    lab_exp = args.get("lab_experiment")
    if isinstance(lab_exp, dict) and lab_exp:
        merged = dict(lab_exp)
        if args.get("cwd") is not None and "cwd" not in merged:
            merged["cwd"] = args.get("cwd")
        return await _handle_lab_bench(merged, ctx)
    code = str(args.get("code") or "")
    if not code.strip():
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "code must not be empty."}),
            summary="empty python code",
            is_dev_tool=True,
        )
    cwd = _resolve_workspace_cwd(args.get("cwd"), ctx)
    reset_session = bool(args.get("reset_session", False))
    raw_timeout = args.get("timeout_s")
    try:
        timeout_s = max(1.0, min(600.0, float(raw_timeout))) if raw_timeout is not None else 60.0
    except (TypeError, ValueError):
        timeout_s = 60.0

    tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    res = await _INTERPRETER_MGR.execute(
        code,
        thread_id=tid,
        cwd=cwd,
        timeout_s=timeout_s,
        reset_session=reset_session,
    )

    img_b64: str | None = res.pop("image_b64", None)
    raw_artifacts = res.pop("artifacts", None) or []
    published_artifacts: list[dict[str, Any]] = []
    if isinstance(raw_artifacts, list) and raw_artifacts:
        store = get_artifact_store()
        for art in raw_artifacts:
            if not isinstance(art, dict) or not str(art.get("content") or "").strip():
                continue
            rec = store.publish(
                thread_id=tid,
                kind=str(art.get("kind") or "html"),
                title=str(art.get("title") or "Python Artifact"),
                content=str(art.get("content") or ""),
                artifact_id=art.get("artifact_id"),
                language=str(art.get("language") or ""),
            )
            emit_artifact_to_context(ctx, rec)
            published_artifacts.append(
                {"artifact_id": rec["artifact_id"], "version": rec["version"], "kind": rec["kind"], "title": rec["title"]}
            )
    if published_artifacts:
        res["published_artifacts"] = published_artifacts
    if img_b64:
        res["figure_captured"] = True

    ok = bool(res.get("ok"))
    dur = res.get("duration_ms", 0)
    summary = f"python_exec ok ({dur}ms)" + (", +figure" if img_b64 else "")
    if not ok:
        summary = str(res.get("error") or "python exception")[:120]
    return ToolResult(
        ok=ok,
        output=json.dumps(res, ensure_ascii=False),
        summary=summary,
        image_b64=img_b64,
        is_dev_tool=True,
    )


async def _handle_lab_bench(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    cwd = _resolve_workspace_cwd(args.get("cwd"), ctx)
    mode = str(args.get("mode") or "").strip().lower()
    if mode not in ("regex", "stats", "profile", "property"):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"Invalid mode: {mode!r}."}),
            summary=f"lab_bench invalid mode: {mode}",
            is_dev_tool=True,
        )
    try:
        res = await asyncio.to_thread(
            run_lab_experiment,
            mode,
            workspace_root=cwd,
            path=args.get("path"),
            pattern=args.get("pattern"),
            flags=str(args.get("flags") or ""),
            samples=args.get("samples"),
            fuzz_count=int(args.get("fuzz_count") or 0),
            seed=int(args.get("seed") if args.get("seed") is not None else 42),
            values=args.get("values"),
            column=args.get("column"),
            bins=int(args.get("bins") if args.get("bins") is not None else 8),
            data=args.get("data"),
            fmt=args.get("fmt"),
            checks=args.get("checks"),
            timeout_s=float(args.get("timeout_s") if args.get("timeout_s") is not None else 3.0),
        )
    except LabContainmentError as exc:
        return ToolResult(
            ok=False,
            denied=True,
            output=json.dumps({"ok": False, "blocked": True, "error": str(exc)}),
            summary=f"lab_bench blocked: {exc}"[:120],
            is_dev_tool=True,
        )
    ok = bool(res.get("ok"))
    summary = f"lab_bench ({mode}) ok ({res.get('duration_ms', 0)}ms)" if ok else str(res.get("error") or "lab_bench failed")[:120]
    return ToolResult(
        ok=ok,
        output=json.dumps(res, ensure_ascii=False),
        summary=summary,
        is_dev_tool=True,
    )


def register_lab_bench_tool(registry: ToolRegistry) -> None:
    """Idempotently register the sandboxed `lab_bench` empirical experiment tool."""
    if registry.get("lab_bench") is not None:
        return
    registry.register(
        ToolSpec(
            name="lab_bench",
            description=(
                "Run a bounded (<5s), deterministic, workspace-contained empirical micro-experiment with secret redaction. "
                "Modes: 'regex' (pattern fuzzing & match rates), 'stats' (numeric distributions/quantiles/histogram), "
                "'profile' (CSV/JSON/JSONL column profiling), 'property' (declarative row invariant checks)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["regex", "stats", "profile", "property"]},
                    "cwd": {"type": ["string", "null"], "description": "Optional workspace root directory."},
                    "path": {"type": ["string", "null"], "description": "Relative/contained file path inside workspace."},
                    "pattern": {"type": ["string", "null"], "description": "Regex pattern for mode='regex'."},
                    "flags": {"type": ["string", "null"], "description": "Regex flags ('i', 'm', 's')."},
                    "samples": {"type": ["array", "null"], "items": {"type": "string"}},
                    "fuzz_count": {"type": ["integer", "null"], "description": "Seeded mutation trials (0..200)."},
                    "seed": {"type": ["integer", "null"], "description": "Deterministic PRNG seed (default 42)."},
                    "values": {"type": ["array", "null"], "description": "Inline numeric values for mode='stats'."},
                    "column": {"type": ["string", "null"], "description": "Column name for CSV/JSON stats."},
                    "bins": {"type": ["integer", "null"], "description": "Histogram bins (2..20, default 8)."},
                    "data": {"description": "Inline records list/dict for mode='profile' or 'property'."},
                    "fmt": {"type": ["string", "null"], "enum": ["csv", "json", "jsonl", "lines", None]},
                    "checks": {"type": ["array", "null"], "items": {"type": "object"}},
                    "timeout_s": {"type": ["number", "null"], "description": "Timeout bound in seconds (0.05..4.9, default 3.0)."},
                },
                "required": ["mode"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_lab_bench,
            mutating=False,
            worker_allowed=True,
            is_dev_tool=True,
            source="lab_bench",
        )
    )


def register_python_interpreter_tools(registry: ToolRegistry) -> None:
    """Register the stateful `python_exec` Code Interpreter tool and `lab_bench` runner."""
    registry.register(
        ToolSpec(
            name="python_exec",
            description=(
                "Execute Python code in a persistent, stateful per-thread Code Interpreter session "
                "(uses the active workspace .venv when available). Variables, imports, and DataFrames persist across calls; "
                "returns stdout, final expression value/Markdown table, tracebacks, auto-captures matplotlib/PIL charts as images, "
                "and exposes publish_artifact(content, title=..., kind='html'|'svg'|'markdown') for the Live Canvas."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Python code to run (final expression value is returned automatically).",
                    },
                    "cwd": {
                        "type": ["string", "null"],
                        "description": "Optional working directory (defaults to active workspace).",
                    },
                    "timeout_s": {
                        "type": ["number", "null"],
                        "description": "Execution timeout in seconds (1..600, default 60).",
                    },
                    "reset_session": {
                        "type": ["boolean", "null"],
                        "description": "Restart a clean interpreter namespace before executing.",
                    },
                    "lab_experiment": {
                        "type": ["object", "null"],
                        "description": "Optional sandboxed lab_bench experiment payload (mode: regex|stats|profile|property) delegated to the contained runner.",
                    },
                },
                "required": ["code"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_python_exec,
            mutating=True,
            worker_allowed=True,
            is_dev_tool=True,
            source="python_interpreter",
        )
    )
    register_lab_bench_tool(registry)
