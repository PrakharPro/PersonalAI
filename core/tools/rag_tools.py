from __future__ import annotations

import asyncio
import json
from typing import Any

from core.indexer import KnowledgeIndexer
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier


def register_rag_tools(registry: ToolRegistry, indexer: KnowledgeIndexer) -> None:
    """Register `knowledge_search` and `knowledge_manage` RAG tools on `registry`."""

    async def _handle_knowledge_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(ok=False, error="query must not be empty.")
        scope = str(args.get("scope") or "all").strip().lower()
        if scope not in ("all", "workspace", "docs"):
            scope = "all"
        raw_ws = args.get("workspace")
        ws_path: str | None = str(raw_ws).strip() if raw_ws else None
        if not ws_path and scope == "workspace":
            active_ws = str(getattr(ctx, "active_workspace_path", "") or "").strip()
            if active_ws:
                ws_path = active_ws
        try:
            top_k = max(1, min(25, int(args.get("top_k", 8) or 8)))
        except (TypeError, ValueError):
            top_k = 8

        hits = await asyncio.to_thread(
            indexer.search,
            query,
            scope=scope,
            workspace_path=ws_path,
            top_k=top_k,
        )
        compact = [
            {
                "file_path": h["file_path"],
                "symbol": h["symbol"],
                "start_line": h["start_line"],
                "end_line": h["end_line"],
                "kind": h["kind"],
                "scope": h["scope"],
                "score": h["score"],
                "snippet": h["snippet"],
            }
            for h in hits
        ]
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "query": query, "scope": scope, "count": len(compact), "results": compact},
                ensure_ascii=False,
            ),
        )

    async def _handle_knowledge_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        raw_path = args.get("path")
        path_str = str(raw_path).strip() if raw_path is not None else ""
        label = str(args.get("label") or "").strip()
        bus = getattr(ctx, "bus", None)

        if action == "status":
            status = await asyncio.to_thread(indexer.get_status)
            return ToolResult(ok=True, output=json.dumps({"ok": True, **status}, ensure_ascii=False))

        if action == "list_folders":
            folders = await asyncio.to_thread(indexer.list_folders)
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "count": len(folders), "folders": folders}, ensure_ascii=False),
            )

        if action == "index_workspace":
            target = path_str or str(getattr(ctx, "active_workspace_path", "") or "").strip()
            if not target:
                return ToolResult(ok=False, error="No workspace path provided and no active_workspace_path set.")
            try:
                stats = await indexer.index_root_async(target, kind="workspace", bus=bus)
            except FileNotFoundError as exc:
                return ToolResult(ok=False, error=str(exc))
            return ToolResult(ok=True, output=json.dumps({"ok": True, "action": action, **stats}, ensure_ascii=False))

        if action == "add_folder":
            if not path_str:
                return ToolResult(ok=False, error="path is required for add_folder.")
            try:
                folder = await asyncio.to_thread(
                    indexer.add_folder,
                    path_str,
                    label=label,
                    kind="docs",
                    auto_index=True,
                    bus=bus,
                )
            except FileNotFoundError as exc:
                return ToolResult(ok=False, error=str(exc))
            return ToolResult(ok=True, output=json.dumps({"ok": True, "action": action, "folder": folder}, ensure_ascii=False))

        if action == "remove_folder":
            if not path_str:
                return ToolResult(ok=False, error="path (or folder id) is required for remove_folder.")
            removed = await asyncio.to_thread(indexer.remove_folder, path_str)
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "action": action, "removed": bool(removed), "target": path_str}, ensure_ascii=False),
            )

        return ToolResult(
            ok=False,
            error=f"Unknown knowledge_manage action {action!r}. Use status|index_workspace|add_folder|remove_folder|list_folders.",
        )

    registry.register(
        ToolSpec(
            name="knowledge_search",
            description=(
                "Hybrid semantic + BM25 search across indexed workspace code (AST symbols) and pinned local docs "
                "(Markdown, PDF, DOCX, text). Returns ranked file paths, symbols, line ranges, and snippets."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language question, symbol name, or technical phrase."},
                    "scope": {
                        "type": "string",
                        "enum": ["all", "workspace", "docs"],
                        "description": "Search scope: all (default), workspace code, or pinned docs.",
                    },
                    "workspace": {"type": "string", "description": "Optional workspace root path filter."},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 25, "description": "Max snippets to return (default 8)."},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_knowledge_search,
            source="rag",
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="knowledge_manage",
            description=(
                "Inspect or update Kiri's semantic knowledge index: check status, incrementally index a workspace, "
                "or pin/unpin/list local documentation folders."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "index_workspace", "add_folder", "remove_folder", "list_folders"],
                        "description": "Management action to perform.",
                    },
                    "path": {"type": "string", "description": "Folder/workspace path (or folder ID for remove_folder)."},
                    "label": {"type": "string", "description": "Optional friendly label for add_folder."},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_knowledge_manage,
            source="rag",
            worker_allowed=True,
        )
    )
