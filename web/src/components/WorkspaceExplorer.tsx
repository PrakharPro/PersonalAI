import { useCallback, useEffect, useState } from "react";
import {
  AtSign,
  ChevronDown,
  ChevronRight,
  FileCode2,
  FileJson,
  FilePlus2,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  Loader2,
  RefreshCw,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { WorkspaceTreeEntry } from "../types";

function extToLanguage(path: string): string {
  const ext = path.split(".").pop()?.toLowerCase() || "";
  const map: Record<string, string> = {
    py: "python",
    ts: "typescript",
    tsx: "tsx",
    js: "javascript",
    jsx: "jsx",
    json: "json",
    md: "markdown",
    html: "html",
    htm: "html",
    css: "css",
    scss: "scss",
    sql: "sql",
    toml: "toml",
    yaml: "yaml",
    yml: "yaml",
    sh: "bash",
    ps1: "powershell",
    rs: "rust",
    go: "go",
    svg: "svg",
  };
  return map[ext] || "text";
}

function FileIcon({ name }: { name: string }) {
  const ext = name.split(".").pop()?.toLowerCase() || "";
  if (["json", "toml", "yaml", "yml"].includes(ext)) {
    return <FileJson className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />;
  }
  if (["py", "ts", "tsx", "js", "jsx", "rs", "go", "css", "html", "sql"].includes(ext)) {
    return <FileCode2 className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />;
  }
  return <FileText className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />;
}

export function WorkspaceExplorer() {
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const injectComposerRef = useWorkbenchStore((s) => s.injectComposerRef);

  const [entries, setEntries] = useState<WorkspaceTreeEntry[]>([]);
  const [rootPath, setRootPath] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [childrenByPath, setChildrenByPath] = useState<Record<string, WorkspaceTreeEntry[]>>({});
  const [creatingKind, setCreatingKind] = useState<"file" | "dir" | null>(null);
  const [newPathDraft, setNewPathDraft] = useState("");

  const loadRoot = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.workspaceTree(activeWorkspace, "", 2);
      setEntries(res.entries || []);
      setRootPath(res.root || activeWorkspace || "");
      const preload: Record<string, WorkspaceTreeEntry[]> = {};
      for (const e of res.entries || []) {
        if (e.is_dir && Array.isArray(e.children)) {
          preload[e.path] = e.children;
        }
      }
      setChildrenByPath(preload);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load workspace tree");
    } finally {
      setLoading(false);
    }
  }, [activeWorkspace]);

  useEffect(() => {
    void loadRoot();
  }, [loadRoot]);

  const toggleDir = async (dirPath: string) => {
    const nextOpen = !expanded[dirPath];
    setExpanded((prev) => ({ ...prev, [dirPath]: nextOpen }));
    if (nextOpen && !childrenByPath[dirPath]) {
      try {
        const res = await api.workspaceTree(activeWorkspace, dirPath, 2);
        setChildrenByPath((prev) => ({ ...prev, [dirPath]: res.entries || [] }));
      } catch {
        // ignore
      }
    }
  };

  const openFileInCanvas = async (entry: WorkspaceTreeEntry) => {
    try {
      const res = await api.workspaceFile(entry.path, activeWorkspace);
      const lang = extToLanguage(entry.path);
      openArtifact(
        {
          id: `ws:${entry.path}`,
          kind: lang === "html" ? "html" : lang === "markdown" ? "markdown" : lang === "svg" ? "svg" : "code",
          title: entry.name,
          language: lang,
          file_path: res.rel_path || entry.path,
          content: res.content || "",
        },
        "edit"
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to open file");
    }
  };

  const createEntry = async () => {
    const target = newPathDraft.trim();
    if (!target || !creatingKind) return;
    try {
      await api.workspaceCreate({
        path: target,
        is_dir: creatingKind === "dir",
        content: "",
        workspace: activeWorkspace,
      });
      setCreatingKind(null);
      setNewPathDraft("");
      await loadRoot();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Create failed");
    }
  };

  const renderNodes = (nodes: WorkspaceTreeEntry[], depth = 0) =>
    nodes.map((node) => {
      const isOpen = Boolean(expanded[node.path]);
      const kids = childrenByPath[node.path] || node.children || [];
      return (
        <div key={node.path}>
          <div
            style={{ paddingLeft: `${8 + depth * 12}px` }}
            className="group flex items-center justify-between gap-1 pr-1.5 py-1 rounded-md text-xs hover:bg-[var(--bg-hover)] transition"
          >
            <button
              type="button"
              onClick={() => (node.is_dir ? void toggleDir(node.path) : void openFileInCanvas(node))}
              className="flex-1 min-w-0 flex items-center gap-1.5 text-left"
              title={node.path}
            >
              {node.is_dir ? (
                <>
                  {isOpen ? (
                    <ChevronDown className="w-3 h-3 text-[var(--text-muted)] shrink-0" />
                  ) : (
                    <ChevronRight className="w-3 h-3 text-[var(--text-muted)] shrink-0" />
                  )}
                  {isOpen ? (
                    <FolderOpen className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
                  ) : (
                    <Folder className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
                  )}
                </>
              ) : (
                <>
                  <span className="w-3 shrink-0" />
                  <FileIcon name={node.name} />
                </>
              )}
              <span className="truncate text-[var(--text-primary)]">{node.name}</span>
            </button>

            {!node.is_dir && (
              <button
                type="button"
                onClick={(ev) => {
                  ev.stopPropagation();
                  injectComposerRef(`file:${node.path}`);
                }}
                title={`Attach @file:${node.path} to chat`}
                aria-label={`Attach ${node.name} to chat`}
                className="opacity-0 group-hover:opacity-100 focus:opacity-100 px-1 py-0.5 rounded text-[10px] font-mono text-[var(--accent-2)] hover:bg-[var(--bg-panel)] inline-flex items-center gap-0.5 shrink-0 transition"
              >
                <AtSign className="w-2.5 h-2.5" />
              </button>
            )}
          </div>

          {node.is_dir && isOpen && kids.length > 0 && <div>{renderNodes(kids, depth + 1)}</div>}
        </div>
      );
    });

  return (
    <div className="flex-1 flex flex-col min-h-0">
      <div className="px-2.5 py-2 border-b border-[var(--border-subtle)] flex items-center justify-between gap-1">
        <span
          title={rootPath}
          className="text-[10.5px] font-mono font-semibold uppercase tracking-wider text-[var(--text-muted)] truncate"
        >
          {rootPath.split(/[\\/]/).filter(Boolean).pop() || "Workspace"}
        </span>
        <div className="flex items-center gap-0.5 shrink-0">
          <button
            type="button"
            onClick={() => {
              setCreatingKind("file");
              setNewPathDraft("");
            }}
            title="New File"
            aria-label="New Workspace File"
            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <FilePlus2 className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => {
              setCreatingKind("dir");
              setNewPathDraft("");
            }}
            title="New Folder"
            aria-label="New Workspace Folder"
            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <FolderPlus className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => void loadRoot()}
            title="Refresh file tree"
            aria-label="Refresh Workspace Tree"
            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {creatingKind && (
        <div className="p-2 border-b border-[var(--border-subtle)] bg-[var(--bg-panel)] space-y-1.5">
          <input
            autoFocus
            value={newPathDraft}
            onChange={(e) => setNewPathDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void createEntry();
              if (e.key === "Escape") setCreatingKind(null);
            }}
            placeholder={creatingKind === "dir" ? "folder/subpath" : "src/example.py"}
            className="w-full px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-xs font-mono outline-none"
          />
          <div className="flex justify-end gap-1">
            <button
              type="button"
              onClick={() => setCreatingKind(null)}
              className="px-2 py-0.5 rounded text-[11px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void createEntry()}
              className="px-2 py-0.5 rounded text-[11px] font-semibold bg-[var(--accent)] text-white"
            >
              Create
            </button>
          </div>
        </div>
      )}

      {error && (
        <div className="px-2.5 py-1.5 text-[11px] text-[var(--danger)] border-b border-[var(--border-subtle)]">
          {error}
        </div>
      )}

      <div className="flex-1 overflow-y-auto p-1.5 space-y-0.5">
        {loading && entries.length === 0 ? (
          <div className="flex items-center justify-center py-8 text-xs text-[var(--text-muted)] gap-1.5">
            <Loader2 className="w-3.5 h-3.5 animate-spin" /> Loading files...
          </div>
        ) : entries.length === 0 ? (
          <div className="text-center py-8 text-xs text-[var(--text-muted)]">No files in workspace.</div>
        ) : (
          renderNodes(entries)
        )}
      </div>
    </div>
  );
}
