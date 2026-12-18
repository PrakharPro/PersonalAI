import { useState } from "react";
import {
  Brain,
  Cpu,
  MessageSquare,
  Plug,
  Plus,
  Search,
  Sliders,
  Trash2,
  Workflow,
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
    nav,
    setNav,
    threads,
    runtime,
    selectThread,
    createThread,
    deleteThread,
  } = useWorkbenchStore();
  const [query, setQuery] = useState("");

  if (railCollapsed) return null;

  const filtered = threads.filter((t) =>
    !query.trim() ? true : t.title.toLowerCase().includes(query.trim().toLowerCase())
  );

  return (
    <aside className="w-64 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-col h-full">
      <div className="p-2.5 space-y-1 border-b border-[var(--border-subtle)]">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = nav === item.id;
          return (
            <button
              key={item.id}
              onClick={() => setNav(item.id)}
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
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search threads..."
            className="bg-transparent text-xs outline-none w-full text-[var(--text-primary)] placeholder:text-[var(--text-muted)]"
          />
        </div>
        <button
          onClick={() => void createThread("New Chat")}
          title="New Thread"
          className="p-1.5 rounded-lg bg-[var(--accent)] text-white hover:opacity-90 transition"
        >
          <Plus className="w-4 h-4" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-3 space-y-1">
        {filtered.map((t) => {
          const active = nav === "chat" && runtime.active_thread_id === t.id;
          return (
            <div
              key={t.id}
              onClick={() => void selectThread(t.id)}
              className={`group flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg cursor-pointer text-xs transition ${
                active
                  ? "bg-[var(--bg-panel)] border border-[var(--border-strong)] text-[var(--text-primary)]"
                  : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
              }`}
            >
              <div className="min-w-0">
                <div className="truncate font-medium">{t.title}</div>
                {t.workspace_path && (
                  <div className="truncate text-[10px] text-[var(--text-muted)]">{t.workspace_path}</div>
                )}
              </div>
              {t.id !== "default" && (
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    void deleteThread(t.id);
                  }}
                  className="opacity-0 group-hover:opacity-100 p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--danger)]"
                  title="Delete Thread"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          );
        })}
      </div>
    </aside>
  );
}
