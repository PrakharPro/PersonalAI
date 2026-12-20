from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid
from typing import Any, Final

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

VALID_ARTIFACT_KINDS: Final[tuple[str, ...]] = (
    "html",
    "react",
    "mermaid",
    "svg",
    "markdown",
    "code",
    "diff",
    "table",
    "json",
)
_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_artifact_id(raw_id: Any, title: str) -> str:
    candidate = str(raw_id or "").strip().lower()
    if not candidate:
        candidate = _SLUG_RE.sub("-", title.strip().lower()).strip("-_")[:48]
    else:
        candidate = _SLUG_RE.sub("-", candidate).strip("-_")[:64]
    return candidate or f"art-{uuid.uuid4().hex[:8]}"


class ArtifactStore:
    """In-memory versioned per-thread artifact store backing the Workbench Live Canvas."""

    def __init__(self) -> None:
        self._by_thread: dict[str, dict[str, list[dict[str, Any]]]] = {}

    def publish(
        self,
        *,
        thread_id: str,
        kind: str,
        title: str,
        content: str,
        artifact_id: str | None = None,
        language: str = "",
        file_path: str = "",
    ) -> dict[str, Any]:
        tid = str(thread_id or "default").strip() or "default"
        norm_kind = str(kind or "markdown").strip().lower()
        if norm_kind not in VALID_ARTIFACT_KINDS:
            norm_kind = "code"
        clean_title = str(title or "Untitled Artifact").strip()[:200] or "Untitled Artifact"
        aid = _normalize_artifact_id(artifact_id, clean_title)
        lang = str(language or "").strip().lower()
        if not lang:
            if norm_kind in ("html", "svg", "mermaid", "markdown", "diff", "json"):
                lang = norm_kind
            elif norm_kind == "react":
                lang = "tsx"

        thread_bucket = self._by_thread.setdefault(tid, {})
        versions = thread_bucket.setdefault(aid, [])
        version = len(versions) + 1
        record: dict[str, Any] = {
            "id": f"{aid}:v{version}",
            "artifact_id": aid,
            "version": version,
            "thread_id": tid,
            "kind": norm_kind,
            "title": clean_title,
            "language": lang,
            "file_path": str(file_path or "").strip(),
            "content": str(content or ""),
            "created_at": _utc_now_iso(),
        }
        versions.append(record)
        return dict(record)

    def list_thread_artifacts(self, thread_id: str = "default") -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        bucket = self._by_thread.get(tid, {})
        out: list[dict[str, Any]] = []
        for versions in bucket.values():
            if versions:
                out.append(dict(versions[-1]))
        return out


_GLOBAL_ARTIFACT_STORE = ArtifactStore()


def get_artifact_store() -> ArtifactStore:
    return _GLOBAL_ARTIFACT_STORE


def emit_artifact_to_context(ctx: ToolContext, record: dict[str, Any]) -> None:
    """Deliver a published artifact payload to `ctx.on_artifact` or EventBus `chat.artifact`."""
    if callable(ctx.on_artifact):
        try:
            ctx.on_artifact(dict(record))
            return
        except Exception:
            pass
    if ctx.bus is not None:
        try:
            ctx.bus.emit_nowait(
                Event(
                    topic="chat.artifact",
                    payload=dict(record),
                    source="artifact_tools",
                    priority=Priority.HIGH,
                )
            )
        except Exception:
            pass


async def _handle_artifact_publish(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    content = str(args.get("content") if args.get("content") is not None else "")
    if not content.strip():
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "content must not be empty."}),
            summary="empty artifact content",
        )
    kind = str(args.get("kind") or "markdown").strip().lower()
    if kind not in VALID_ARTIFACT_KINDS:
        return ToolResult(
            ok=False,
            output=json.dumps(
                {"ok": False, "error": f"Unsupported kind {kind!r}. Valid: {list(VALID_ARTIFACT_KINDS)}"}
            ),
            summary=f"invalid artifact kind {kind}",
        )
    title = str(args.get("title") or "Artifact").strip() or "Artifact"
    artifact_id = str(args.get("artifact_id") or "").strip() or None
    language = str(args.get("language") or "").strip()
    raw_save = str(args.get("save_path") or args.get("file_path") or "").strip()
    saved_path_str = ""

    if raw_save:
        base_ws = str(getattr(ctx, "active_workspace_path", "") or "").strip()
        expanded = Path(os.path.expandvars(os.path.expanduser(raw_save)))
        if not expanded.is_absolute() and base_ws:
            expanded = Path(os.path.expandvars(os.path.expanduser(base_ws))) / expanded
        dest = expanded.resolve(strict=False)

        def _write_disk() -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)

        try:
            await asyncio.to_thread(_write_disk)
            saved_path_str = str(dest)
        except OSError as exc:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Failed saving artifact to {dest}: {exc}"}),
                summary=f"artifact save failed: {exc}",
            )

    tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
    record = _GLOBAL_ARTIFACT_STORE.publish(
        thread_id=tid,
        kind=kind,
        title=title,
        content=content,
        artifact_id=artifact_id,
        language=language,
        file_path=saved_path_str,
    )
    emit_artifact_to_context(ctx, record)

    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "artifact_id": record["artifact_id"],
                "version": record["version"],
                "kind": record["kind"],
                "title": record["title"],
                "file_path": saved_path_str or None,
                "chars": len(content),
            },
            ensure_ascii=False,
        ),
        summary=f"published {record['kind']} artifact '{record['title']}' (v{record['version']})",
    )


def register_artifact_tools(registry: ToolRegistry) -> None:
    """Register the Workbench Live Canvas `artifact_publish` tool."""
    registry.register(
        ToolSpec(
            name="artifact_publish",
            description=(
                "Publish or update an interactive live artifact directly in Kiri's Workbench Canvas split-pane "
                "(supports live HTML/CSS/JS apps, React/TSX components, Mermaid diagrams, SVG graphics, Markdown reports, "
                "code previews, diffs, and data tables). Reuse the same artifact_id to push v2/v3 updates cleanly."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": list(VALID_ARTIFACT_KINDS),
                        "description": "Artifact rendering mode in Workbench Canvas.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Display title shown in the Canvas header.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Full source/markup content of the artifact.",
                    },
                    "artifact_id": {
                        "type": ["string", "null"],
                        "description": "Stable slug ID to version updates across turns (auto-generated from title when omitted).",
                    },
                    "language": {
                        "type": ["string", "null"],
                        "description": "Optional syntax-highlighting language for code/diff artifacts (e.g. 'python', 'tsx').",
                    },
                    "save_path": {
                        "type": ["string", "null"],
                        "description": "Optional file path to also write the artifact to disk.",
                    },
                },
                "required": ["kind", "title", "content"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_artifact_publish,
            mutating=False,
            worker_allowed=True,
            source="artifacts",
        )
    )
