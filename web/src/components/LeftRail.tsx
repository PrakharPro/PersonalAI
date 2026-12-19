import { useEffect, useRef, useState } from "react";
import {
  Brain,
  Check,
  Cpu,
  FolderGit2,
  MessageSquare,
  Pencil,
  Pin,
  PinOff,
  Plug,
  Plus,
  Search,
  Sliders,
  Trash2,
  Workflow,
  X,
} from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { NavSection } from "../types";

const NAV_ITEMS: Array<{ id: NavSection; label: string; icon: typeof MessageSquare }> = [
  { id: "chat", label: "Chat", icon: MessageSquare },
  { id: "runs", label: "Runs & Dev", icon: Cpu },
  { id: "automations", label: "Automations & Skills", icon: Workflow },
  { id: "memory", label: "Memory & Journal", icon: Brain },
  { id: "mcp", label: "MCP Hub", icon: Plug },
  { id: "studio", label: "Studio", icon: Sliders },
];

export function LeftRail() {
  const {
    railCollapsed,
    mobileRailOpen,
    setMobileRailOpen,
    nav,
    setNav,
    threads,
    runtime,
    streamingByThread,
    statusByThread,
    approvalsByThread,
    selectThread,
    createThread,
    renameThread,
    togglePinThread,
    setThreadWorkspace,
    deleteThread,
  } = useWorkbenchStore();

  const [query, setQuery] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState("");
  const [wsEditingId, setWsEditingId] = useState<string | null>(null);
  const [draftWs, setDraftWs] = useState("");
  const searchRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    const onFocusSearch = () => {
      if (window.innerWidth < 768) {
        setMobileRailOpen(true);
      }
      window.setTimeout(() => searchRef.current?.focus(), 20);
    };
    window.addEventListener("kiri:focus-thread-search", onFocusSearch);
    return () => window.removeEventListener("kiri:focus-thread-search", onFocusSearch);
  }, [setMobileRailOpen]);

  const filtered = threads.filter((t) => {
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      t.title.toLowerCase().includes(q) ||
      (t.workspace_path || "").toLowerCase().includes(q)
    );
  });

  const startRename = (id: string, currentTitle: string) => {
    setEditingId(id);
    setDraftTitle(currentTitle);
    setWsEditingId(null);
  };

  const commitRename = async (id: string) => {
    const clean = draftTitle.trim();
    setEditingId(null);
    if (clean) {
      await renameThread(id, clean);
    }
  };

  const startWorkspaceEdit = (id: string, currentWs: string) => {
    setWsEditingId(id);
    setDraftWs(currentWs || "");
    setEditingId(null);
  };

  const commitWorkspace = async (id: string) => {
    setWsEditingId(null);
    await setThreadWorkspace(id, draftWs);
  };

  const railBody = (
    <aside
      aria-label="Navigation and Threads"
      className="w-68 md:w-64 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-col h-full"
    >
      <div className="p-2.5 space-y-1 border-b border-[var(--border-subtle)]">
        <div className="flex items-center justify-between md:hidden pb-1 mb-1 border-b border-[var(--border-subtle)]">
          <span className="text-xs font-semibold text-[var(--text-secondary)] px-1">Kiri Navigation</span>
          <button
            type="button"
            onClick={() => setMobileRailOpen(false)}
            aria-label="Close navigation drawer"
            className="p-1 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = nav === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setNav(item.id)}
              aria-current={active ? "page" : undefined}
              className={`w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-xs font-medium transition ${
                active
                  ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
              }`}
            >
              <Icon className="w-4 h-4 shrink-0" />
              <span>{item.label}</span>
            </button>
          );
        })}
      </div>

      <div className="p-2.5 flex items-center gap-1.5">
        <div className="flex-1 flex items-center gap-1.5 px-2 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
          <input
            ref={searchRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search threads... (Ctrl+K)"
            aria-label="Search threads"
            className="bg-transparent text-xs outline-none w-full text-[var(--text-primary)] placeholder:text-[var(--text-muted)]"
          />
          {query && (
            <button
              type="button"
              onClick={() => setQuery("")}
              aria-label="Clear thread search"
              className="text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            >
              <X className="w-3 h-3" />
            </button>
          )}
        </div>
        <button
          type="button"
          onClick={() => void createThread("New Chat")}
          title="New Thread (Ctrl+N)"
          aria-label="New Thread"
          className="p-1.5 rounded-lg bg-[var(--accent)] text-white hover:opacity-90 transition shrink-0"
        >
          <Plus className="w-4 h-4" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-3 space-y-1" role="list" aria-label="Chat threads">
        {filtered.map((t) => {
          const active = nav === "chat" && runtime.active_thread_id === t.id;
          const isStreaming = Boolean(streamingByThread[t.id] || statusByThread[t.id]);
          const hasApproval = Boolean(approvalsByThread[t.id]);
          const isRenaming = editingId === t.id;
          const isEditingWs = wsEditingId === t.id;

          return (
            <div
              key={t.id}
              role="listitem"
              data-thread-id={t.id}
              className={`group rounded-lg text-xs transition border ${
                active
                  ? "bg-[var(--bg-panel)] border-[var(--border-strong)] text-[var(--text-primary)]"
                  : "border-transparent text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
              }`}
            >
              {isRenaming ? (
                <div className="flex items-center gap-1 p-1.5">
                  <input
                    autoFocus
                    value={draftTitle}
                    onChange={(e) => setDraftTitle(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        void commitRename(t.id);
                      } else if (e.key === "Escape") {
                        setEditingId(null);
                      }
                    }}
                    aria-label="Rename thread"
                    className="flex-1 min-w-0 px-1.5 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-xs text-[var(--text-primary)] outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => void commitRename(t.id)}
                    aria-label="Save thread title"
                    className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--ok)]"
                  >
                    <Check className="w-3.5 h-3.5" />
                  </button>
                  <button
                    type="button"
                    onClick={() => setEditingId(null)}
                    aria-label="Cancel rename"
                    className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              ) : (
                <div className="flex items-center justify-between gap-1 px-2 py-1.5">
                  <button
                    type="button"
                    onClick={() => void selectThread(t.id)}
                    aria-current={active ? "true" : undefined}
                    className="flex-1 min-w-0 text-left flex items-start gap-2 py-0.5 rounded focus-visible:outline-none"
                  >
                    <span className="mt-1.5 shrink-0 flex items-center justify-center w-2 h-2">
                      {hasApproval ? (
                        <span
                          className="w-2 h-2 rounded-full bg-[var(--warn)] animate-pulse"
                          title="Approval pending"
                        />
                      ) : isStreaming ? (
                        <span
                          className="w-2 h-2 rounded-full bg-[var(--accent)] animate-pulse"
                          title="Streaming response"
                        />
                      ) : t.pinned ? (
                        <Pin className="w-2.5 h-2.5 text-[var(--accent)]" />
                      ) : (
                        <span className="w-1.5 h-1.5 rounded-full bg-[var(--border-strong)]" />
                      )}
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{t.title}</div>
                      {t.workspace_path && (
                        <div className="truncate text-[10px] text-[var(--text-muted)] flex items-center gap-1 mt-0.5">
                          <FolderGit2 className="w-2.5 h-2.5 shrink-0" />
                          <span className="truncate">{t.workspace_path}</span>
                        </div>
                      )}
                    </div>
                  </button>

                  <div className="flex items-center gap-0.5 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition-opacity shrink-0">
                    <button
                      type="button"
                      onClick={() => void togglePinThread(t.id)}
                      className={`p-1 rounded hover:bg-[var(--bg-hover)] ${
                        t.pinned ? "text-[var(--accent)]" : "text-[var(--text-muted)]"
                      }`}
                      title={t.pinned ? "Unpin Thread" : "Pin Thread"}
                      aria-label={t.pinned ? `Unpin ${t.title}` : `Pin ${t.title}`}
                    >
                      {t.pinned ? <PinOff className="w-3 h-3" /> : <Pin className="w-3 h-3" />}
                    </button>
                    <button
                      type="button"
                      onClick={() => startRename(t.id, t.title)}
                      className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                      title="Rename Thread"
                      aria-label={`Rename ${t.title}`}
                    >
                      <Pencil className="w-3 h-3" />
                    </button>
                    <button
                      type="button"
                      onClick={() => startWorkspaceEdit(t.id, t.workspace_path)}
                      className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                      title="Bind Workspace Folder"
                      aria-label={`Set workspace for ${t.title}`}
                    >
                      <FolderGit2 className="w-3 h-3" />
                    </button>
                    {t.id !== "default" && (
                      <button
                        type="button"
                        onClick={() => void deleteThread(t.id)}
                        className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--danger)]"
                        title="Delete Thread"
                        aria-label={`Delete ${t.title}`}
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    )}
                  </div>
                </div>
              )}

              {isEditingWs && (
                <div className="flex items-center gap-1 px-2 pb-2">
                  <input
                    autoFocus
                    value={draftWs}
                    onChange={(e) => setDraftWs(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        void commitWorkspace(t.id);
                      } else if (e.key === "Escape") {
                        setWsEditingId(null);
                      }
                    }}
                    placeholder="C:\path\to\workspace"
                    aria-label="Thread workspace path"
                    className="flex-1 min-w-0 px-1.5 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-[11px] font-mono text-[var(--text-primary)] outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => void commitWorkspace(t.id)}
                    aria-label="Save workspace path"
                    className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--ok)]"
                  >
                    <Check className="w-3 h-3" />
                  </button>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </aside>
  );

  return (
    <>
      {!railCollapsed && <div className="hidden md:flex h-full">{railBody}</div>}
      {mobileRailOpen && (
        <div className="fixed inset-0 z-40 flex md:hidden">
          <div
            className="fixed inset-0 bg-black/55 backdrop-blur-xs"
            onClick={() => setMobileRailOpen(false)}
            aria-hidden="true"
          />
          <div className="relative z-10 h-full shadow-2xl">{railBody}</div>
        </div>
      )}
    </>
  );
}
