import { useMemo, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileCode2,
  FileMinus,
  FilePlus,
  Loader2,
  Undo2,
} from "lucide-react";
import { api } from "../../api";
import { useWorkbenchStore } from "../../store";
import type { ToolTrace } from "../../types";
import { DiffLinesView } from "../CodeBlock";

export const TURN_CHANGES_TRACE_NAME = "__turn_changes__";

export interface TurnChangeFileEntry {
  path: string;
  status: "created" | "modified" | "deleted";
  added: number;
  removed: number;
  diff: string;
}

export interface TurnChangesSummary {
  turn_id: string;
  thread_id: string;
  workspace_path: string;
  total_added: number;
  total_removed: number;
  reverted?: boolean;
  files: TurnChangeFileEntry[];
}

export function extractTurnChanges(traces?: ToolTrace[]): TurnChangesSummary | null {
  if (!Array.isArray(traces) || traces.length === 0) return null;
  for (let i = traces.length - 1; i >= 0; i -= 1) {
    const tr = traces[i];
    if (tr?.tool_name !== TURN_CHANGES_TRACE_NAME || !tr.output_preview) continue;
    try {
      const parsed = JSON.parse(tr.output_preview) as TurnChangesSummary;
      if (parsed && Array.isArray(parsed.files) && parsed.files.length > 0) {
        return parsed;
      }
    } catch {
      return null;
    }
  }
  return null;
}

function inferLang(filePath: string): string {
  const low = filePath.toLowerCase();
  if (low.endsWith(".tsx")) return "tsx";
  if (low.endsWith(".ts")) return "typescript";
  if (low.endsWith(".jsx")) return "jsx";
  if (low.endsWith(".js") || low.endsWith(".mjs")) return "javascript";
  if (low.endsWith(".py")) return "python";
  if (low.endsWith(".html") || low.endsWith(".htm")) return "html";
  if (low.endsWith(".css")) return "css";
  if (low.endsWith(".json")) return "json";
  if (low.endsWith(".md")) return "markdown";
  if (low.endsWith(".toml")) return "toml";
  if (low.endsWith(".yaml") || low.endsWith(".yml")) return "yaml";
  if (low.endsWith(".ps1")) return "powershell";
  if (low.endsWith(".sh")) return "bash";
  return "text";
}

export function TurnChangesCard({ traces }: { traces?: ToolTrace[] }) {
  const summary = useMemo(() => extractTurnChanges(traces), [traces]);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const [expanded, setExpanded] = useState(false);
  const [openDiffPath, setOpenDiffPath] = useState<string | null>(null);
  const [reverting, setReverting] = useState(false);
  const [reverted, setReverted] = useState<boolean>(Boolean(summary?.reverted));
  const [revertError, setRevertError] = useState<string | null>(null);

  if (!summary || summary.files.length === 0) return null;

  const handleRevert = async () => {
    if (reverting || reverted) return;
    setReverting(true);
    setRevertError(null);
    try {
      const res = await api.revertTurnChanges(summary.thread_id, summary.turn_id);
      if (res.ok) {
        setReverted(true);
      } else {
        setRevertError(res.error || "Undo failed");
      }
    } catch (err) {
      setRevertError(err instanceof Error ? err.message : "Undo failed");
    } finally {
      setReverting(false);
    }
  };

  const handleOpenInCanvas = async (file: TurnChangeFileEntry) => {
    try {
      const lang = inferLang(file.path);
      if (file.status === "deleted") {
        openArtifact(
          {
            kind: "diff",
            title: `${file.path} (deleted)`,
            language: lang,
            file_path: file.path,
            content: file.diff,
          },
          "diff"
        );
        return;
      }
      const res = await api.workspaceFile(file.path, summary.workspace_path);
      openArtifact(
        {
          kind: lang === "html" ? "html" : "code",
          title: file.path,
          language: lang,
          file_path: file.path,
          content: res.content || "",
        },
        lang === "html" ? "preview" : "code"
      );
    } catch {
      openArtifact(
        {
          kind: "diff",
          title: `${file.path} (diff)`,
          language: "diff",
          file_path: file.path,
          content: file.diff,
        },
        "diff"
      );
    }
  };

  return (
    <div className="mt-2.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-panel)]/80 overflow-hidden text-xs">
      <div className="px-3 py-2 flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          className="flex items-center gap-2 min-w-0 flex-1 text-left"
        >
          {expanded ? (
            <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
          ) : (
            <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
          )}
          <FileCode2 className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
          <span className="font-medium text-[var(--text-primary)] truncate">
            {summary.files.length} file{summary.files.length === 1 ? "" : "s"} changed
          </span>
          <span className="font-mono text-[11px] text-emerald-400 shrink-0">+{summary.total_added}</span>
          <span className="font-mono text-[11px] text-rose-400 shrink-0">-{summary.total_removed}</span>
        </button>

        <button
          type="button"
          disabled={reverting || reverted}
          onClick={() => void handleRevert()}
          className={`px-2 py-0.5 rounded-md border text-[10.5px] font-medium inline-flex items-center gap-1 shrink-0 transition ${
            reverted
              ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-300"
              : "border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          }`}
          title="Restore all files touched in this turn to their pre-turn state"
        >
          {reverting ? (
            <Loader2 className="w-3 h-3 animate-spin" />
          ) : reverted ? (
            <Check className="w-3 h-3" />
          ) : (
            <Undo2 className="w-3 h-3" />
          )}
          {reverted ? "Reverted" : "Undo Turn"}
        </button>
      </div>

      {revertError && (
        <div className="px-3 pb-1.5 text-[10.5px] text-[var(--danger)]">{revertError}</div>
      )}

      {expanded && (
        <div className="border-t border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
          {summary.files.map((f) => {
            const diffOpen = openDiffPath === f.path;
            return (
              <div key={f.path} className="bg-[var(--bg-base)]/40">
                <div className="px-3 py-1.5 flex items-center justify-between gap-2">
                  <button
                    type="button"
                    onClick={() => setOpenDiffPath(diffOpen ? null : f.path)}
                    className="flex items-center gap-2 min-w-0 flex-1 text-left hover:text-[var(--text-primary)]"
                  >
                    {f.status === "created" ? (
                      <FilePlus className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                    ) : f.status === "deleted" ? (
                      <FileMinus className="w-3.5 h-3.5 text-rose-400 shrink-0" />
                    ) : (
                      <FileCode2 className="w-3.5 h-3.5 text-amber-400 shrink-0" />
                    )}
                    <span className="font-mono text-[11.5px] truncate text-[var(--text-primary)]">{f.path}</span>
                    <span className="font-mono text-[10px] text-emerald-400 shrink-0">+{f.added}</span>
                    <span className="font-mono text-[10px] text-rose-400 shrink-0">-{f.removed}</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleOpenInCanvas(f)}
                    className="px-1.5 py-0.5 rounded hover:bg-[var(--bg-hover)] text-[10.5px] text-[var(--accent)] inline-flex items-center gap-1 shrink-0"
                    title="Open file in Canvas"
                  >
                    <ExternalLink className="w-3 h-3" /> Canvas
                  </button>
                </div>
                {diffOpen && f.diff && (
                  <div className="border-t border-[var(--border-subtle)] bg-[var(--code-bg)]">
                    <DiffLinesView diffText={f.diff} compact />
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
