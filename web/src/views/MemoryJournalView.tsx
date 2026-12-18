import { useEffect, useState } from "react";
import { Search, Trash2 } from "lucide-react";
import { api } from "../api";

export function MemoryJournalView() {
  const [query, setQuery] = useState("");
  const [memories, setMemories] = useState<Array<Record<string, unknown>>>([]);
  const [diary, setDiary] = useState<Array<Record<string, unknown>>>([]);
  const [activity, setActivity] = useState<Array<Record<string, unknown>>>([]);

  const load = async (q = "") => {
    const res = await api.getMemory(q);
    setMemories((res.memories as Array<Record<string, unknown>>) || []);
    setDiary((res.diary as Array<Record<string, unknown>>) || []);
    setActivity((res.activity as Array<Record<string, unknown>>) || []);
  };

  useEffect(() => {
    void load();
  }, []);

  return (
    <div className="flex-1 overflow-y-auto p-6 space-y-6">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h2 className="text-lg font-semibold">Memory, Episodic Diary &amp; Activity Log</h2>
          <p className="text-xs text-[var(--text-secondary)]">
            Search, inspect, or forget durable facts stored in local SQLite.
          </p>
        </div>
        <div className="flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void load(query);
            }}
            placeholder="Search memories..."
            className="bg-transparent text-xs outline-none w-52"
          />
        </div>
      </div>

      <section className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Active Memories ({memories.length})
        </h3>
        <div className="space-y-1.5">
          {memories.map((m, i) => (
            <div key={String(m.id || i)} className="p-3 rounded-xl glass-card flex items-center justify-between gap-3 text-xs">
              <div>
                <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] mr-2 text-[10px]">
                  {String(m.category || "fact")}
                </span>
                <span>{String(m.content || "")}</span>
              </div>
              {typeof m.id === "number" && (
                <button
                  onClick={() => void api.deleteMemory(m.id as number).then(() => load(query))}
                  className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--danger)]"
                  title="Forget memory"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          ))}
        </div>
      </section>

      {diary.length > 0 && (
        <section className="space-y-2">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">Diary Entries</h3>
          <div className="space-y-2">
            {diary.slice(0, 12).map((d, i) => (
              <div key={String(d.id || i)} className="p-3 rounded-xl glass-card text-xs">
                <div className="text-[10px] text-[var(--text-muted)] mb-1">{String(d.created_at || "")}</div>
                <div>{String(d.summary || d.content || "")}</div>
              </div>
            ))}
          </div>
        </section>
      )}

      {activity.length > 0 && (
        <section className="space-y-2">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Recent Tool &amp; Action Log
          </h3>
          <div className="space-y-1">
            {activity.slice(0, 20).map((a, i) => (
              <div key={String(a.id || i)} className="px-3 py-2 rounded-lg bg-[var(--bg-panel)] text-[11px] font-mono">
                [{String(a.action_type || "")}] {String(a.summary || "")}
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
