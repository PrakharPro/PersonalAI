import { useEffect, useMemo, useRef, useState } from "react";
import {
  Brain,
  Check,
  Cpu,
  Crown,
  Download,
  FolderGit2,
  GitBranch,
  Home,
  MessageSquare,
  MoreHorizontal,
  Pencil,
  Pin,
  PinOff,
  Plus,
  Search,
  Settings,
  Trash2,
  Workflow,
  X,
} from "lucide-react";
import { countActiveRuns, useWorkbenchStore } from "../store";
import type { NavSection, ThreadSummary } from "../types";
import { WorkspaceExplorer } from "./WorkspaceExplorer";

const NAV_ITEMS: Array<{ id: NavSection; label: string; icon: typeof MessageSquare; shortcut: string }> = [
  { id: "command", label: "Home", icon: Home, shortcut: "Ctrl+0" },
  { id: "chat", label: "Chat", icon: MessageSquare, shortcut: "Ctrl+1" },
  { id: "runs", label: "Runs", icon: Cpu, shortcut: "Ctrl+2" },
  { id: "capabilities", label: "Caps", icon: Workflow, shortcut: "Ctrl+3" },
  { id: "memory", label: "Memory", icon: Brain, shortcut: "Ctrl+4" },
  { id: "celestia", label: "Celestia", icon: Crown, shortcut: "Ctrl+5" },
];

function groupThreadsByDate(threads: ThreadSummary[]): Array<{ label: string; items: ThreadSummary[] }> {
  const pinned: ThreadSummary[] = [];
  const today: ThreadSummary[] = [];
  const yesterday: ThreadSummary[] = [];
  const older: ThreadSummary[] = [];

  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 86_400_000;

  for (const t of threads) {
    if (t.pinned) {
      pinned.push(t);
      continue;
    }
    const ms = Date.parse(t.updated_at || t.created_at || "");
    if (!Number.isNaN(ms) && ms >= startOfToday) today.push(t);
    else if (!Number.isNaN(ms) && ms >= startOfYesterday) yesterday.push(t);
    else older.push(t);
  }

  return [
    { label: "Pinned", items: pinned },
    { label: "Today", items: today },
    { label: "Yesterday", items: yesterday },
    { label: "Older", items: older },
  ].filter((g) => g.items.length > 0);
}

export function LeftRail() {
  const railCollapsed = useWorkbenchStore((s) => s.railCollapsed);
  const mobileRailOpen = useWorkbenchStore((s) => s.mobileRailOpen);
  const setMobileRailOpen = useWorkbenchStore((s) => s.setMobileRailOpen);
  const nav = useWorkbenchStore((s) => s.nav);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const unreadCelestiaCount = useWorkbenchStore((s) => s.unreadCelestiaCount);
  const threads = useWorkbenchStore((s) => s.threads);
  const activeTid = useWorkbenchStore((s) => s.runtime.active_thread_id);
  const streamingByThread = useWorkbenchStore((s) => s.streamingByThread);
  const statusByThread = useWorkbenchStore((s) => s.statusByThread);
  const approvalsByThread = useWorkbenchStore((s) => s.approvalsByThread);
  const subagents = useWorkbenchStore((s) => s.subagents);
  const projectRuns = useWorkbenchStore((s) => s.projectRuns);
  const shellJobs = useWorkbenchStore((s) => s.shellJobs);
  const workerJobs = useWorkbenchStore((s) => s.workerJobs);
  const rsiRuns = useWorkbenchStore((s) => s.rsiRuns);

  const selectThread = useWorkbenchStore((s) => s.selectThread);
  const createThread = useWorkbenchStore((s) => s.createThread);
  const renameThread = useWorkbenchStore((s) => s.renameThread);
  const togglePinThread = useWorkbenchStore((s) => s.togglePinThread);
  const setThreadWorkspace = useWorkbenchStore((s) => s.setThreadWorkspace);
  const deleteThread = useWorkbenchStore((s) => s.deleteThread);
  const branchThreadFrom = useWorkbenchStore((s) => s.branchThreadFrom);
  const messagesByThread = useWorkbenchStore((s) => s.messagesByThread);
  const setCommandPaletteOpen = useWorkbenchStore((s) => s.setCommandPaletteOpen);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const railTab = useWorkbenchStore((s) => s.railTab);
  const setRailTab = useWorkbenchStore((s) => s.setRailTab);

  const [menuId, setMenuId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState("");
  const [wsEditingId, setWsEditingId] = useState<string | null>(null);
  const [draftWs, setDraftWs] = useState("");
  const menuRef = useRef<HTMLDivElement | null>(null);

  const activeRunsCount = countActiveRuns({
    subagents,
    projectRuns,
    shellJobs,
    workerJobs,
    rsiRuns,
  });

  useEffect(() => {
    if (!menuId) return;
    const onOutside = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuId(null);
        setConfirmDeleteId(null);
      }
    };
    window.addEventListener("mousedown", onOutside);
    return () => window.removeEventListener("mousedown", onOutside);
  }, [menuId]);

  const groups = useMemo(() => groupThreadsByDate(threads), [threads]);

  const exportThreadMarkdown = (t: ThreadSummary) => {
    const msgs = messagesByThread[t.id] || [];
    const md = [
      `# ${t.title}`,
      t.workspace_path ? `\nWorkspace: \`${t.workspace_path}\`\n` : "",
      ...msgs.map((m) => `### ${m.role === "user" ? "User" : "Kiri"}\n\n${m.content || m.text || ""}\n`),
    ].join("\n---\n\n");
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${t.title.replace(/[^a-z0-9-_]+/gi, "_").toLowerCase() || "chat"}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const railBody = (
    <aside
      aria-label="Navigation and Threads"
      className="w-64 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col h-full select-none"
    >
      {/* Top 4 Core Destinations */}
      <div className="p-2 space-y-1 border-b border-[var(--border-subtle)]">
        <div className="flex items-center justify-between md:hidden px-1 pb-1">
          <span className="text-xs font-semibold text-[var(--text-secondary)]">Kiri</span>
          <button
            type="button"
            aria-label="Close navigation drawer"
            onClick={() => setMobileRailOpen(false)}
            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="grid grid-cols-3 gap-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = nav === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setNav(item.id)}
                title={`${item.id === "capabilities" ? "Capabilities" : item.id === "command" ? "APEX Command Center" : item.id === "celestia" ? "Celestia Neural Cockpit" : item.label} (${item.shortcut})`}
                aria-label={item.id === "capabilities" ? "Capabilities" : item.id === "command" ? "Command Center" : item.label}
                aria-current={active ? "page" : undefined}
                className={`relative flex flex-col items-center justify-center gap-1 py-2 rounded-lg text-[10.5px] font-medium transition ${
                  active
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="w-4 h-4" />
                <span className="truncate max-w-full px-0.5">{item.label}</span>
                {item.id === "runs" && activeRunsCount > 0 && (
                  <span className="absolute top-1 right-1.5 w-2 h-2 rounded-full bg-[var(--ok)] animate-pulse" />
                )}
                {item.id === "celestia" && unreadCelestiaCount > 0 && (
                  <span
                    aria-hidden="true"
                    className="absolute top-0.5 right-1 min-w-[14px] h-[14px] px-1 rounded-full bg-amber-400 text-[#090a0f] text-[9px] font-bold flex items-center justify-center shadow"
                  >
                    {unreadCelestiaCount > 9 ? "9+" : unreadCelestiaCount}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Threads | Files Segmented Toggle */}
      <div className="px-2 pt-2 flex items-center gap-1">
        <div
          role="tablist"
          aria-label="Sidebar mode"
          className="w-full grid grid-cols-2 p-0.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]"
        >
          <button
            type="button"
            role="tab"
            aria-selected={railTab === "threads"}
            onClick={() => setRailTab("threads")}
            className={`py-1 rounded-md text-[11px] font-medium transition ${
              railTab === "threads"
                ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
          >
            Threads
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={railTab === "files"}
            onClick={() => setRailTab("files")}
            className={`py-1 rounded-md text-[11px] font-medium transition ${
              railTab === "files"
                ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
          >
            Files
          </button>
        </div>
      </div>

      {railTab === "files" ? (
        <WorkspaceExplorer />
      ) : (
      <>
      {/* Command Palette Trigger + New Thread */}
      <div className="p-2 flex items-center gap-1.5">
        <button
          type="button"
          onClick={() => setCommandPaletteOpen(true)}
          className="flex-1 h-8 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--border-strong)] flex items-center justify-between gap-2 text-xs text-[var(--text-muted)] hover:text-[var(--text-primary)] transition"
        >
          <span className="inline-flex items-center gap-1.5 truncate">
            <Search className="w-3.5 h-3.5 shrink-0" />
            Search...
          </span>
          <kbd className="text-[10px] font-mono px-1 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)]">
            Ctrl+K
          </kbd>
        </button>
        <button
          type="button"
          onClick={() => void createThread("New Chat")}
          title="New Thread (Ctrl+N)"
          aria-label="New Thread"
          className="h-8 w-8 rounded-lg bg-[var(--accent)] text-white hover:opacity-90 flex items-center justify-center shrink-0 transition"
        >
          <Plus className="w-4 h-4" />
        </button>
      </div>

      {/* Temporal Thread Groups */}
      <div className="flex-1 overflow-y-auto px-2 pb-2 space-y-3" role="list" aria-label="Chat threads">
        {groups.map((group) => (
          <div key={group.label} className="space-y-0.5">
            <div className="px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
              {group.label}
            </div>
            {group.items.map((t) => {
              const active = nav === "chat" && activeTid === t.id;
              const isStreaming = Boolean(streamingByThread[t.id] || statusByThread[t.id]);
              const hasApproval = Boolean(approvalsByThread[t.id]);
              const isRenaming = editingId === t.id;
              const isEditingWs = wsEditingId === t.id;
              const menuOpen = menuId === t.id;

              return (
                <div
                  key={t.id}
                  role="listitem"
                  data-thread-id={t.id}
                  className={`group relative rounded-lg text-xs transition ${
                    active
                      ? "bg-[var(--bg-panel)] text-[var(--text-primary)] shadow-sm ring-1 ring-[var(--border-strong)]"
                      : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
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
                            setEditingId(null);
                            if (draftTitle.trim()) void renameThread(t.id, draftTitle.trim());
                          } else if (e.key === "Escape") {
                            setEditingId(null);
                          }
                        }}
                        className="flex-1 min-w-0 px-1.5 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-xs outline-none"
                      />
                      <button
                        type="button"
                        onClick={() => {
                          setEditingId(null);
                          if (draftTitle.trim()) void renameThread(t.id, draftTitle.trim());
                        }}
                        className="p-1 text-[var(--ok)]"
                      >
                        <Check className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  ) : (
                    <div className="flex items-center gap-1 px-2 py-1.5">
                      <button
                        type="button"
                        aria-current={active ? "true" : undefined}
                        onClick={() => void selectThread(t.id)}
                        className="flex-1 min-w-0 text-left flex items-start gap-2"
                      >
                        <span className="mt-1.5 w-2 h-2 shrink-0 flex items-center justify-center">
                          {hasApproval ? (
                            <span className="w-2 h-2 rounded-full bg-[var(--warn)] animate-pulse" />
                          ) : isStreaming ? (
                            <span className="w-2 h-2 rounded-full bg-[var(--accent)] animate-pulse" />
                          ) : t.pinned ? (
                            <Pin className="w-2.5 h-2.5 text-[var(--accent)]" />
                          ) : (
                            <span className={`w-1.5 h-1.5 rounded-full ${active ? "bg-[var(--accent)]" : "bg-[var(--border-strong)]"}`} />
                          )}
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="truncate font-medium">{t.title}</div>
                          {t.workspace_path && (
                            <div className="truncate text-[10px] text-[var(--text-muted)] font-mono flex items-center gap-1 mt-0.5">
                              <FolderGit2 className="w-2.5 h-2.5 shrink-0" />
                              <span className="truncate">{t.workspace_path.split(/[\\/]/).pop()}</span>
                            </div>
                          )}
                        </div>
                      </button>

                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          setConfirmDeleteId(null);
                          setMenuId(menuOpen ? null : t.id);
                        }}
                        aria-label={`Thread actions for ${t.title}`}
                        className={`p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--text-primary)] transition shrink-0 ${
                          menuOpen ? "opacity-100" : "opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
                        }`}
                      >
                        <MoreHorizontal className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  )}

                  {menuOpen && (
                    <div
                      ref={menuRef}
                      className="absolute right-1 top-full mt-1 w-44 rounded-xl glass-panel p-1 z-40 text-[11.5px] space-y-0.5"
                    >
                      <button
                        type="button"
                        onClick={() => {
                          setMenuId(null);
                          void togglePinThread(t.id);
                        }}
                        className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                      >
                        {t.pinned ? <PinOff className="w-3.5 h-3.5" /> : <Pin className="w-3.5 h-3.5" />}
                        {t.pinned ? "Unpin" : "Pin"}
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setMenuId(null);
                          setEditingId(t.id);
                          setDraftTitle(t.title);
                        }}
                        className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                        Rename
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setMenuId(null);
                          setWsEditingId(t.id);
                          setDraftWs(t.workspace_path || "");
                        }}
                        className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                      >
                        <FolderGit2 className="w-3.5 h-3.5" />
                        Bind Workspace
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setMenuId(null);
                          void selectThread(t.id).then(() => branchThreadFrom());
                        }}
                        className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                      >
                        <GitBranch className="w-3.5 h-3.5" />
                        Duplicate / Branch
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setMenuId(null);
                          exportThreadMarkdown(t);
                        }}
                        className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                      >
                        <Download className="w-3.5 h-3.5" />
                        Export Markdown
                      </button>
                      {t.id !== "default" && (
                        <button
                          type="button"
                          onClick={() => {
                            if (confirmDeleteId === t.id) {
                              setMenuId(null);
                              setConfirmDeleteId(null);
                              void deleteThread(t.id);
                            } else {
                              setConfirmDeleteId(t.id);
                            }
                          }}
                          className="w-full px-2 py-1.5 rounded-lg hover:bg-[var(--danger)]/15 text-[var(--danger)] flex items-center gap-2 text-left font-medium"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                          {confirmDeleteId === t.id ? "Click to Confirm" : "Delete"}
                        </button>
                      )}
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
                            setWsEditingId(null);
                            void setThreadWorkspace(t.id, draftWs);
                          } else if (e.key === "Escape") {
                            setWsEditingId(null);
                          }
                        }}
                        placeholder="C:\path\to\repo"
                        className="flex-1 min-w-0 px-1.5 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] text-[10.5px] font-mono outline-none"
                      />
                      <button
                        type="button"
                        onClick={() => {
                          setWsEditingId(null);
                          void setThreadWorkspace(t.id, draftWs);
                        }}
                        className="p-1 text-[var(--ok)]"
                      >
                        <Check className="w-3 h-3" />
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        ))}
      </div>
      </>
      )}

      {/* Footer Settings Button */}
      <div className="p-2 border-t border-[var(--border-subtle)]">
        <button
          type="button"
          onClick={() => openSettingsModal("general")}
          className="w-full px-2.5 py-2 rounded-lg text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] flex items-center justify-between transition"
        >
          <span className="inline-flex items-center gap-2 font-medium">
            <Settings className="w-3.5 h-3.5" />
            Settings &amp; Studio
          </span>
          <kbd className="text-[10px] font-mono text-[var(--text-muted)]">Ctrl+,</kbd>
        </button>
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
