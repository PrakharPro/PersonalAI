import { useEffect, useMemo, useState } from "react";
import { Check, CheckCircle2, Pencil, Pin, Plus, RotateCcw, Search, Trash2, X } from "lucide-react";
import { api } from "../api";
import type { MemoryRecordItem, OpenLoopItem } from "../types";

type MemoryTab = "facts" | "loops" | "diary" | "activity";

const CATEGORIES = ["facts", "preferences", "goals", "projects", "decisions", "workflows", "habits", "entities"];

export function MemoryJournalView() {
  const [tab, setTab] = useState<MemoryTab>("facts");
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<string>("all");
  const [memories, setMemories] = useState<MemoryRecordItem[]>([]);
  const [openLoops, setOpenLoops] = useState<OpenLoopItem[]>([]);
  const [diary, setDiary] = useState<Array<Record<string, unknown>>>([]);
  const [activity, setActivity] = useState<Array<Record<string, unknown>>>([]);

  const [newContent, setNewContent] = useState("");
  const [newCategory, setNewCategory] = useState("facts");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState("");

  const load = async (q = "") => {
    const res = await api.getMemory(q);
    setMemories(res.memories || []);
    setOpenLoops(res.open_loops || []);
    setDiary(res.diary || []);
    setActivity(res.activity || []);
  };

  useEffect(() => {
    const t = window.setTimeout(() => void load(query), 180);
    return () => window.clearTimeout(t);
  }, [query]);

  const categoriesPresent = useMemo(
    () => Array.from(new Set(memories.map((m) => m.category || "facts"))),
    [memories]
  );

  const visibleMemories = useMemo(
    () =>
      memories
        .filter((m) => categoryFilter === "all" || (m.category || "facts") === categoryFilter)
        .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))),
    [memories, categoryFilter]
  );

  const addFact = async () => {
    if (!newContent.trim()) return;
    await api.createMemory({ category: newCategory, content: newContent.trim(), importance: 7 });
    setNewContent("");
    await load(query);
  };

  const tabs: Array<{ id: MemoryTab; label: string; count: number }> = [
    { id: "facts", label: "Facts & Preferences", count: memories.length },
    { id: "loops", label: "Open Loops", count: openLoops.length },
    { id: "diary", label: "Episodic Diary", count: diary.length },
    { id: "activity", label: "Activity Audit", count: activity.length },
  ];

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header */}
      <div className="px-5 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-3 flex-wrap">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">Memory Vault</h2>
          <div className="flex items-center p-0.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
            {tabs.map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`px-2.5 py-1 rounded-lg text-[11.5px] font-medium transition ${
                  tab === t.id
                    ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                {t.label} <span className="font-mono text-[10px] opacity-65 ml-0.5">{t.count}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center gap-1.5 px-2.5 h-8 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Live search memory..."
            className="bg-transparent text-xs outline-none w-48"
          />
          {query && (
            <button type="button" onClick={() => setQuery("")} className="text-[var(--text-muted)]">
              <X className="w-3 h-3" />
            </button>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
        {/* FACTS */}
        {tab === "facts" && (
          <>
            <div className="p-3 rounded-xl glass-card flex flex-wrap gap-2">
              <select
                value={newCategory}
                onChange={(e) => setNewCategory(e.target.value)}
                className="px-2.5 py-1.5 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
              >
                {CATEGORIES.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
              <input
                value={newContent}
                onChange={(e) => setNewContent(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void addFact();
                }}
                placeholder="Add a durable fact, coding preference, or project decision..."
                className="flex-1 min-w-[200px] px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
              />
              <button
                type="button"
                onClick={() => void addFact()}
                className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
              >
                <Plus className="w-3.5 h-3.5" /> Add Fact
              </button>
            </div>

            {categoriesPresent.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {["all", ...categoriesPresent].map((cat) => (
                  <button
                    key={cat}
                    type="button"
                    onClick={() => setCategoryFilter(cat)}
                    className={`px-2.5 py-1 rounded-full text-[11px] font-medium capitalize border transition ${
                      categoryFilter === cat
                        ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                        : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)]"
                    }`}
                  >
                    {cat}
                  </button>
                ))}
              </div>
            )}

            <div className="space-y-1.5">
              {visibleMemories.map((m) => {
                const isPinned = Boolean(m.pinned);
                const isEditing = editingId === m.id;
                return (
                  <div
                    key={m.id}
                    className={`p-3 rounded-xl glass-card flex items-center justify-between gap-3 ${
                      isPinned ? "border-[var(--accent)]/40" : ""
                    }`}
                  >
                    <div className="flex-1 min-w-0 flex items-center gap-2.5">
                      <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] text-[10px] font-mono capitalize shrink-0">
                        {m.category || "fact"}
                      </span>
                      {isEditing ? (
                        <input
                          autoFocus
                          value={editDraft}
                          onChange={(e) => setEditDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              setEditingId(null);
                              void api.updateMemory(m.id, { content: editDraft }).then(() => load(query));
                            } else if (e.key === "Escape") {
                              setEditingId(null);
                            }
                          }}
                          className="flex-1 px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] outline-none"
                        />
                      ) : (
                        <span className="text-[var(--text-primary)] select-text">{m.content}</span>
                      )}
                    </div>

                    <div className="flex items-center gap-1 shrink-0">
                      {isEditing ? (
                        <button
                          type="button"
                          onClick={() => {
                            setEditingId(null);
                            void api.updateMemory(m.id, { content: editDraft }).then(() => load(query));
                          }}
                          className="p-1 text-[var(--ok)]"
                        >
                          <Check className="w-3.5 h-3.5" />
                        </button>
                      ) : (
                        <>
                          <button
                            type="button"
                            onClick={() => void api.updateMemory(m.id, { pinned: !isPinned }).then(() => load(query))}
                            className={`p-1 rounded hover:bg-[var(--bg-hover)] ${isPinned ? "text-[var(--accent)]" : "text-[var(--text-muted)]"}`}
                            title={isPinned ? "Unpin memory" : "Pin memory"}
                          >
                            <Pin className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setEditingId(m.id);
                              setEditDraft(m.content);
                            }}
                            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                            title="Edit memory"
                          >
                            <Pencil className="w-3.5 h-3.5" />
                          </button>
                        </>
                      )}
                      <button
                        type="button"
                        onClick={() => void api.deleteMemory(m.id).then(() => load(query))}
                        className="p-1 rounded hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                        title="Forget memory"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          </>
        )}

        {/* OPEN LOOPS */}
        {tab === "loops" && (
          <div className="space-y-2">
            {openLoops.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No open loops tracked right now.</div>
            ) : (
              openLoops.map((loop) => (
                <div key={loop.id} className="p-3.5 rounded-xl glass-card flex items-center justify-between gap-3">
                  <div className="min-w-0 space-y-0.5">
                    <div className="font-medium text-[var(--text-primary)]">
                      {loop.topic || loop.summary || loop.content || `Loop #${loop.id}`}
                    </div>
                    {loop.summary && loop.topic && (
                      <div className="text-[11px] text-[var(--text-secondary)]">{loop.summary}</div>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => void api.resolveOpenLoop(loop.id, "resolved").then(() => load(query))}
                      className="px-2.5 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] font-medium inline-flex items-center gap-1 hover:bg-[var(--ok)]/25"
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" /> Resolve
                    </button>
                    <button
                      type="button"
                      onClick={() => void api.resolveOpenLoop(loop.id, "dismissed").then(() => load(query))}
                      className="px-2 py-1 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        )}

        {/* EPISODIC DIARY */}
        {tab === "diary" && (
          <div className="space-y-2">
            {diary.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No diary entries recorded yet.</div>
            ) : (
              diary.map((d, i) => (
                <div key={String(d.id || i)} className="p-4 rounded-xl glass-card space-y-1">
                  <div className="text-[10.5px] font-mono text-[var(--text-muted)]">{String(d.created_at || d.day_key || "")}</div>
                  <div className="text-[var(--text-primary)] leading-relaxed select-text">{String(d.summary || d.content || "")}</div>
                </div>
              ))
            )}
          </div>
        )}

        {/* ACTIVITY AUDIT */}
        {tab === "activity" && (
          <div className="space-y-1.5">
            {activity.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No recent activity logged.</div>
            ) : (
              activity.map((a, i) => {
                const targetIds = Array.isArray(a.target_ids) ? a.target_ids : [];
                const canRestore =
                  String(a.action_type || "").includes("forget") && targetIds.length > 0 && typeof targetIds[0] === "number";
                return (
                  <div key={String(a.id || i)} className="px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] flex items-center justify-between gap-2 font-mono text-[11px]">
                    <div className="truncate">
                      <span className="text-[var(--accent)] mr-2">[{String(a.action_type || "")}]</span>
                      <span className="text-[var(--text-primary)]">{String(a.summary || "")}</span>
                    </div>
                    {canRestore && (
                      <button
                        type="button"
                        onClick={() => void api.restoreMemory(targetIds[0] as number).then(() => load(query))}
                        className="px-2 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] inline-flex items-center gap-1 shrink-0"
                      >
                        <RotateCcw className="w-3 h-3" /> Restore
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>
    </div>
  );
}
