import { useCallback, useEffect, useState } from "react";
import { Check, Clipboard, Clock, Copy, Globe, Monitor, RefreshCw, Search, Terminal } from "lucide-react";
import { api } from "../api";
import type { RecallSnapshot, RecallSummary } from "../types";

const KINDS = [
  { id: "", label: "All" },
  { id: "window", label: "Window" },
  { id: "browser", label: "Browser" },
  { id: "clipboard", label: "Clipboard" },
  { id: "terminal", label: "Terminal" },
] as const;

export function RecallTimelineView() {
  const [kind, setKind] = useState<string>("");
  const [query, setQuery] = useState("");
  const [snapshots, setSnapshots] = useState<RecallSnapshot[]>([]);
  const [clipboard, setClipboard] = useState<RecallSnapshot[]>([]);
  const [summary, setSummary] = useState<RecallSummary>({});
  const [copiedId, setCopiedId] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [listRes, clipRes, sumRes] = await Promise.all([
        query.trim()
          ? api.recallSearch(query.trim(), kind).then((r) => r.results || [])
          : api.recallTimeline(kind, 24, 60).then((r) => r.snapshots || []),
        api.recallClipboard(25).then((r) => r.items || []).catch(() => []),
        api.recallSummary(24).then((r) => r.summary || {}).catch(() => ({})),
      ]);
      setSnapshots(listRes);
      setClipboard(clipRes);
      setSummary(sumRes);
    } finally {
      setLoading(false);
    }
  }, [kind, query]);

  useEffect(() => {
    const t = window.setTimeout(() => void load(), 160);
    return () => window.clearTimeout(t);
  }, [load]);

  const copyClip = (item: RecallSnapshot) => {
    void navigator.clipboard.writeText(item.content || "");
    setCopiedId(item.id);
    window.setTimeout(() => setCopiedId(null), 1400);
  };

  const iconForKind = (k: string) => {
    if (k === "browser") return <Globe className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />;
    if (k === "clipboard") return <Clipboard className="w-3.5 h-3.5 text-[var(--warn)] shrink-0" />;
    if (k === "terminal") return <Terminal className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />;
    return <Monitor className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />;
  };

  return (
    <div className="space-y-4">
      {/* Search + Kind Filter Pills + Activity Summary */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 flex-1 min-w-[240px]">
          <div className="flex-1 flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
            <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search past windows, tabs, terminal logs, OCR, clipboard..."
              aria-label="Search photographic recall"
              className="flex-1 bg-transparent text-xs outline-none"
            />
          </div>
          <button
            type="button"
            onClick={() => void load()}
            className="p-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)]"
            title="Refresh timeline"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1">
          {KINDS.map((k) => (
            <button
              key={k.label}
              type="button"
              onClick={() => setKind(k.id)}
              className={`px-2.5 py-1 rounded-full text-[11px] font-medium border transition ${
                kind === k.id
                  ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)]"
              }`}
            >
              {k.label}
            </button>
          ))}
        </div>
      </div>

      {/* Activity Summary Chips */}
      <div className="flex flex-wrap items-center gap-2 text-[11px]">
        <span className="px-2.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] font-mono">
          24h Snapshots: <strong>{summary.total_snapshots ?? snapshots.length}</strong>
        </span>
        {(summary.top_apps || []).slice(0, 4).map((a, idx) => {
          const name = Array.isArray(a) ? a[0] : a.app || a.app_name || "app";
          const cnt = Array.isArray(a) ? a[1] : a.count || 0;
          return (
            <span
              key={`${name}:${idx}`}
              className="px-2.5 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-mono"
            >
              {name} ({cnt})
            </span>
          );
        })}
      </div>

      {/* Split: Temporal Timeline + Clipboard Vault Sidebar */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 space-y-2">
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)] inline-flex items-center gap-1.5">
            <Clock className="w-3.5 h-3.5" />
            Temporal Recall Feed ({snapshots.length})
          </div>
          {snapshots.length === 0 ? (
            <div className="p-8 rounded-2xl glass-card text-center text-xs text-[var(--text-muted)]">
              No recall snapshots match yet. Desktop window switches, Chrome tabs, and clipboard copies appear here automatically.
            </div>
          ) : (
            <div className="space-y-2">
              {snapshots.map((s) => (
                <div key={s.id} className="p-3 rounded-xl glass-card space-y-1 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {iconForKind(s.kind)}
                      <span className="font-semibold text-[var(--text-primary)] truncate">
                        {s.window_title || s.app_name || s.kind}
                      </span>
                      <span className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] text-[10px] font-mono uppercase text-[var(--text-muted)]">
                        {s.kind}
                      </span>
                    </div>
                    {s.created_at && (
                      <span className="text-[10px] font-mono text-[var(--text-muted)] shrink-0">
                        {String(s.created_at).slice(11, 19) || String(s.created_at)}
                      </span>
                    )}
                  </div>
                  {s.url && <div className="text-[10.5px] font-mono text-[var(--accent-2)] truncate">{s.url}</div>}
                  <div className="text-[11.5px] text-[var(--text-secondary)] whitespace-pre-wrap line-clamp-3">
                    {s.content}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Clipboard Vault */}
        <div className="p-4 rounded-2xl glass-card space-y-2.5 h-fit">
          <div className="text-xs font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
            <Clipboard className="w-3.5 h-3.5 text-[var(--warn)]" />
            Clipboard Vault ({clipboard.length})
          </div>
          {clipboard.length === 0 ? (
            <div className="text-[11px] text-[var(--text-muted)]">No clipboard snapshots captured yet.</div>
          ) : (
            <div className="space-y-1.5 max-h-[420px] overflow-y-auto">
              {clipboard.map((c) => (
                <div
                  key={c.id}
                  className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-2 text-xs"
                >
                  <div className="min-w-0 font-mono text-[11px] text-[var(--text-secondary)] line-clamp-3 break-all">
                    {c.content}
                  </div>
                  <button
                    type="button"
                    onClick={() => copyClip(c)}
                    title="Copy to clipboard"
                    className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] shrink-0"
                  >
                    {copiedId === c.id ? <Check className="w-3.5 h-3.5 text-[var(--ok)]" /> : <Copy className="w-3.5 h-3.5" />}
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
