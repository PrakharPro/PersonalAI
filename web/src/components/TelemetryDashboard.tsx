import { useCallback, useEffect, useState } from "react";
import { BarChart3, RefreshCw, Sparkles } from "lucide-react";
import { api } from "../api";
import type { TelemetryAnalytics } from "../types";

export function TelemetryDashboard() {
  const [analytics, setAnalytics] = useState<TelemetryAnalytics | null>(null);
  const [loading, setLoading] = useState(false);
  const [probePrompt, setProbePrompt] = useState("");
  const [recResult, setRecResult] = useState<Record<string, unknown> | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.telemetryAnalytics(168);
      setAnalytics(res.analytics || null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runProbe = async () => {
    if (!probePrompt.trim()) return;
    const res = await api.telemetryRecommend(probePrompt.trim());
    setRecResult(res.recommendation || null);
  };

  const providers = analytics?.by_provider || [];
  const maxTtft = Math.max(100, ...providers.map((p) => Number(p.avg_ttft_ms || 0)));

  return (
    <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
          <BarChart3 className="w-4 h-4 text-[var(--accent)]" />
          Adaptive Routing &amp; Cost Analytics (7d)
        </div>
        <button
          type="button"
          onClick={() => void load()}
          className="px-2.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] inline-flex items-center gap-1.5"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          Refresh
        </button>
      </div>

      {/* KPI Cards */}
      <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
        <div className="p-4 rounded-2xl glass-card">
          <div className="text-[11px] text-[var(--text-muted)]">Total Turns</div>
          <div className="text-2xl font-bold font-mono mt-1">{analytics?.total_turns ?? 0}</div>
        </div>
        <div className="p-4 rounded-2xl glass-card">
          <div className="text-[11px] text-[var(--text-muted)]">Est. Cost (USD)</div>
          <div className="text-2xl font-bold font-mono mt-1 text-[var(--accent)]">
            ${Number(analytics?.total_cost_usd ?? 0).toFixed(4)}
          </div>
        </div>
        <div className="p-4 rounded-2xl glass-card">
          <div className="text-[11px] text-[var(--text-muted)]">Cache Hit Rate</div>
          <div className="text-2xl font-bold font-mono mt-1 text-[var(--ok)]">
            {Math.round(Number(analytics?.cache_hit_rate ?? 0) * 100)}%
          </div>
        </div>
        <div className="p-4 rounded-2xl glass-card">
          <div className="text-[11px] text-[var(--text-muted)]">Avg TTFT</div>
          <div className="text-2xl font-bold font-mono mt-1">
            {Math.round(Number(analytics?.avg_ttft_ms ?? 0))}ms
          </div>
        </div>
        <div className="p-4 rounded-2xl glass-card">
          <div className="text-[11px] text-[var(--text-muted)]">Success Rate</div>
          <div className="text-2xl font-bold font-mono mt-1 text-[var(--ok)]">
            {Math.round(Number(analytics?.success_rate ?? 1) * 100)}%
          </div>
        </div>
      </div>

      {/* Pure-SVG Provider Latency & Cost Bar Chart + Task Breakdown */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="p-4 rounded-2xl glass-card space-y-3">
          <div className="font-semibold text-[var(--text-primary)]">Provider Latency &amp; Cost</div>
          {providers.length === 0 ? (
            <div className="py-8 text-center text-[var(--text-muted)]">
              No provider telemetry recorded yet.
            </div>
          ) : (
            <svg viewBox={`0 0 460 ${Math.max(120, providers.length * 46)}`} aria-label="Provider Latency Bar Chart" className="w-full">
              {providers.map((p, idx) => {
                const y = 12 + idx * 44;
                const barW = Math.max(8, Math.round((Number(p.avg_ttft_ms || 0) / maxTtft) * 250));
                const cost = Number(p.cost_usd ?? p.total_cost_usd ?? 0);
                return (
                  <g key={p.provider}>
                    <text x={0} y={y + 15} fill="var(--text-primary)" fontSize="11" fontFamily="monospace">
                      {p.provider}
                    </text>
                    <rect x={100} y={y + 4} width={250} height={16} rx={5} fill="rgba(148,163,184,0.12)" />
                    <rect x={100} y={y + 4} width={barW} height={16} rx={5} fill="#7c6cff" />
                    <text x={360} y={y + 15} fill="var(--text-secondary)" fontSize="10.5" fontFamily="monospace">
                      {Math.round(p.avg_ttft_ms)}ms • ${cost.toFixed(3)}
                    </text>
                  </g>
                );
              })}
            </svg>
          )}
        </div>

        <div className="p-4 rounded-2xl glass-card space-y-3">
          <div className="font-semibold text-[var(--text-primary)]">Task Kind Breakdown</div>
          {(analytics?.by_task_kind || []).length === 0 ? (
            <div className="py-8 text-center text-[var(--text-muted)]">No task distribution data yet.</div>
          ) : (
            <div className="space-y-2">
              {(analytics?.by_task_kind || []).map((tk) => (
                <div
                  key={tk.task_kind}
                  className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between font-mono"
                >
                  <span className="capitalize text-[var(--text-primary)]">{tk.task_kind}</span>
                  <span className="text-[var(--text-secondary)]">
                    {tk.turns} turns • ${Number(tk.cost_usd ?? tk.total_cost_usd ?? 0).toFixed(4)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Smart Route Tester */}
      <div className="p-4 rounded-2xl glass-card space-y-3">
        <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
          <Sparkles className="w-3.5 h-3.5 text-[var(--accent)]" />
          Smart Route Recommender
        </div>
        <div className="flex gap-2">
          <input
            value={probePrompt}
            onChange={(e) => setProbePrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void runProbe();
            }}
            placeholder="Test prompt (e.g. 'Refactor async SQLite connection pooling and write unit tests')..."
            className="flex-1 px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
          />
          <button
            type="button"
            onClick={() => void runProbe()}
            className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold"
          >
            Recommend
          </button>
        </div>
        {recResult && (
          <div className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[11px] space-y-1">
            <div>
              Task: <strong className="text-[var(--accent)]">{String(recResult.task_kind || "")}</strong> • Provider:{" "}
              <strong className="text-[var(--ok)]">{String(recResult.recommended_provider || "")}</strong> ({String(recResult.recommended_tier || "")})
            </div>
            {Boolean(recResult.reason) && <div className="text-[var(--text-secondary)]">{String(recResult.reason)}</div>}
          </div>
        )}
      </div>
    </div>
  );
}
