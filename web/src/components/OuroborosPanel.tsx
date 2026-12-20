import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  ArrowRight,
  CheckCircle2,
  Cpu,
  Gauge,
  HeartPulse,
  Infinity as InfinityIcon,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  XCircle,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { OuroborosOverview } from "../types";

const GOV_MODES = [
  { id: "apex", label: "Apex", desc: "Max cloud intelligence" },
  { id: "balanced", label: "Balanced", desc: "Smart tier shifting" },
  { id: "eco", label: "Eco", desc: "Fast + cache priority" },
  { id: "survival_offline", label: "Offline Survival", desc: "100% local Ollama" },
] as const;

function ScoreRing({ label, value, color }: { label: string; value: number; color: string }) {
  const clamped = Math.max(0, Math.min(100, Math.round(value)));
  const r = 28;
  const circ = 2 * Math.PI * r;
  const offset = circ - (clamped / 100) * circ;
  return (
    <div className="flex items-center gap-3">
      <svg width="70" height="70" viewBox="0 0 70 70" aria-label={`${label} ${clamped}%`} className="shrink-0">
        <circle cx="35" cy="35" r={r} fill="none" stroke="rgba(148,163,184,0.16)" strokeWidth="6" />
        <circle
          cx="35"
          cy="35"
          r={r}
          fill="none"
          stroke={color}
          strokeWidth="6"
          strokeLinecap="round"
          strokeDasharray={circ}
          strokeDashoffset={offset}
          transform="rotate(-90 35 35)"
        />
        <text x="35" y="39" textAnchor="middle" fill="var(--text-primary)" fontSize="14" fontWeight="700" fontFamily="monospace">
          {clamped}
        </text>
      </svg>
      <div>
        <div className="text-[11px] text-[var(--text-muted)]">{label}</div>
        <div className="text-sm font-semibold text-[var(--text-primary)]">{clamped}/100</div>
      </div>
    </div>
  );
}

export function OuroborosPanel() {
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);

  const [data, setData] = useState<OuroborosOverview | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [budgetDraft, setBudgetDraft] = useState("5.00");
  const [toast, setToast] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.ouroborosOverview();
      setData(res);
      if (typeof res.governor?.daily_budget_usd === "number") {
        setBudgetDraft(String(res.governor.daily_budget_usd));
      }
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const showToast = (msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(null), 2400);
  };

  const runMetabolism = async () => {
    setBusyAction("cycle");
    try {
      await api.ouroborosRunCycle({ trigger: "manual", workspace_path: activeWorkspace || undefined });
      await load();
      showToast("Ouroboros 4-phase metabolism cycle completed.");
    } finally {
      setBusyAction(null);
    }
  };

  const runHealNow = async () => {
    setBusyAction("heal");
    try {
      const res = await api.immuneHealNow();
      await load();
      const cnt = Number((res.result as Record<string, unknown> | undefined)?.healed_count ?? 0);
      showToast(`Immune auto-heal complete (${cnt} actions applied).`);
    } finally {
      setBusyAction(null);
    }
  };

  const runSentinel = async () => {
    setBusyAction("sentinel");
    try {
      await api.sentinelRun();
      await load();
      showToast("Capability Sentinel benchmark finished.");
    } finally {
      setBusyAction(null);
    }
  };

  const setGovMode = async (mode: string) => {
    setBusyAction(`gov:${mode}`);
    try {
      await api.governorConfig({ mode });
      await load();
    } finally {
      setBusyAction(null);
    }
  };

  const saveBudget = async () => {
    const val = Number.parseFloat(budgetDraft);
    if (Number.isNaN(val) || val < 0) return;
    await api.governorConfig({ daily_budget_usd: val });
    await load();
    showToast(`Daily budget set to $${val.toFixed(2)}`);
  };

  const toggleDaemon = async () => {
    const nextEnabled = !(data?.ouroboros?.enabled ?? true);
    await api.ouroborosConfig({ enabled: nextEnabled });
    await load();
  };

  const healthScore = Number(data?.immune?.health_score ?? 100);
  const sentinelScore = Number(data?.sentinel?.latest?.score ?? 100);
  const govMode = String(data?.governor?.mode || "balanced");
  const spend = Number(data?.governor?.daily_spend_usd ?? 0);
  const budget = Number(data?.governor?.daily_budget_usd ?? 5);
  const budgetPct = budget > 0 ? Math.min(100, Math.round((spend / budget) * 100)) : 0;
  const probes = data?.sentinel?.latest?.probes || [];
  const trend = data?.sentinel?.trend || [];
  const incidents = data?.immune?.recent_incidents || [];
  const recentCycles = data?.ouroboros?.recent_cycles || [];
  const cum = data?.ouroboros?.cumulative || {};

  const sparklinePts = useMemo(() => {
    const pts = trend.length >= 2 ? trend.map((t) => Number(t.score || 0)) : [sentinelScore, sentinelScore];
    return pts
      .map((v, i) => {
        const x = 12 + (i / Math.max(1, pts.length - 1)) * 376;
        const y = 76 - (Math.max(0, Math.min(100, v)) / 100) * 62;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
  }, [trend, sentinelScore]);

  const phases = [
    { step: "1", title: "Digest & Consolidate", stat: `${cum.facts_linked ?? 0} linked` },
    { step: "2", title: "Evolve Prompts", stat: `${cum.domains_evolved ?? 0} evolved` },
    { step: "3", title: "Synthesize Skills", stat: `${cum.skills_synthesized ?? 0} skills` },
    { step: "4", title: "Sentinel & Auto-Heal", stat: `${cum.issues_healed ?? 0} healed` },
  ];

  return (
    <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
      {toast && (
        <div className="px-3.5 py-2 rounded-xl bg-emerald-500/15 border border-emerald-400/30 text-emerald-300 font-medium">
          {toast}
        </div>
      )}

      {/* Vitality Hero Strip */}
      <div className="p-5 rounded-2xl glass-card border-emerald-400/25 flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-6">
          <ScoreRing label="Immune Health" value={healthScore} color="#34d399" />
          <ScoreRing label="Sentinel IQ" value={sentinelScore} color="#fbbf24" />
          <div className="space-y-1">
            <div className="text-[11px] text-[var(--text-muted)]">Governor Mode</div>
            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full font-mono text-[11px] bg-[var(--accent-soft)] text-[var(--accent)] capitalize">
              <Gauge className="w-3.5 h-3.5" />
              {govMode.replace("_", " ")}
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void runMetabolism()}
            className="px-3.5 py-2 rounded-xl bg-gradient-to-r from-emerald-500 to-violet-500 text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-50"
          >
            {busyAction === "cycle" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <InfinityIcon className="w-3.5 h-3.5" />}
            Run Metabolism Cycle
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void runHealNow()}
            className="px-3 py-2 rounded-xl bg-emerald-500/15 border border-emerald-400/30 text-emerald-300 font-semibold inline-flex items-center gap-1.5 disabled:opacity-50"
          >
            {busyAction === "heal" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <HeartPulse className="w-3.5 h-3.5" />}
            Auto-Heal Now
          </button>
          <button
            type="button"
            disabled={busyAction !== null}
            onClick={() => void runSentinel()}
            className="px-3 py-2 rounded-xl bg-amber-500/15 border border-amber-400/30 text-amber-300 font-semibold inline-flex items-center gap-1.5 disabled:opacity-50"
          >
            {busyAction === "sentinel" ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <ShieldCheck className="w-3.5 h-3.5" />}
            Run Sentinel Benchmark
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="p-2 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]"
            title="Refresh vitality"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {/* 4-Phase Metabolism Loop + Daemon Control */}
      <div className="p-4 rounded-2xl glass-card space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
            <Sparkles className="w-4 h-4 text-amber-400" />
            Ouroboros 4-Phase Self-Sustaining Metabolism ({data?.ouroboros?.total_cycles ?? 0} cycles)
          </div>
          <button
            type="button"
            onClick={() => void toggleDaemon()}
            className={`px-3 py-1 rounded-lg border text-[11px] font-semibold inline-flex items-center gap-1 ${
              data?.ouroboros?.enabled !== false
                ? "bg-emerald-500/15 border-emerald-400/30 text-emerald-300"
                : "bg-[var(--bg-base)] border-[var(--border-subtle)] text-[var(--text-muted)]"
            }`}
          >
            {data?.ouroboros?.enabled !== false ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
            {data?.ouroboros?.enabled !== false ? "Autonomous Daemon ON" : "Daemon Paused"}
          </button>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-4 gap-2 items-center">
          {phases.map((p, idx) => (
            <div key={p.step} className="flex items-center gap-2">
              <div className="flex-1 p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1">
                <div className="text-[10px] font-mono text-amber-300">PHASE {p.step}</div>
                <div className="font-semibold text-[var(--text-primary)]">{p.title}</div>
                <div className="text-[10.5px] font-mono text-[var(--text-muted)]">{p.stat}</div>
              </div>
              {idx < phases.length - 1 && <ArrowRight className="w-4 h-4 text-[var(--text-muted)] hidden sm:block shrink-0" />}
            </div>
          ))}
        </div>

        {recentCycles.length > 0 && (
          <div className="flex flex-wrap gap-1.5 pt-1">
            {recentCycles.slice(0, 4).map((c, i) => (
              <span
                key={String(c.cycle_id ?? i)}
                className="px-2 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[10.5px] text-[var(--text-secondary)]"
              >
                #{String(c.cycle_id ?? i + 1)} • {String(c.trigger || "manual")} • {String(c.status || "ok")}
              </span>
            ))}
          </div>
        )}
      </div>

      {/* Compute Governor & Survival Shield + Immune Ledger & Sentinel Trend */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Compute Governor Card */}
        <div className="p-4 rounded-2xl glass-card space-y-3">
          <div className="flex items-center justify-between">
            <span className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
              <Cpu className="w-4 h-4 text-[var(--accent)]" />
              Compute Governor &amp; Survival Shield
            </span>
            <span className="px-2 py-0.5 rounded-full font-mono text-[10.5px] bg-emerald-500/15 text-emerald-300">
              {data?.governor?.cache_hits ?? 0} cache hits • ${Number(data?.governor?.est_usd_saved ?? 0).toFixed(3)} saved
            </span>
          </div>

          <div className="grid grid-cols-2 gap-2">
            {GOV_MODES.map((m) => {
              const active = govMode === m.id;
              return (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => void setGovMode(m.id)}
                  className={`p-2.5 rounded-xl border text-left transition ${
                    active
                      ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--text-primary)]"
                      : "bg-[var(--bg-base)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:border-[var(--border-strong)]"
                  }`}
                >
                  <div className="font-semibold">{m.label}</div>
                  <div className="text-[10.5px] text-[var(--text-muted)]">{m.desc}</div>
                </button>
              );
            })}
          </div>

          <div className="space-y-1.5 pt-1">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--text-secondary)]">Daily USD Budget</span>
              <div className="flex items-center gap-1.5">
                <input
                  value={budgetDraft}
                  onChange={(e) => setBudgetDraft(e.target.value)}
                  aria-label="Daily USD budget"
                  className="w-20 px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-right outline-none"
                />
                <button
                  type="button"
                  onClick={() => void saveBudget()}
                  className="px-2.5 py-1 rounded bg-[var(--accent)] text-white font-semibold"
                >
                  Save
                </button>
              </div>
            </div>
            <div className="h-2 rounded-full bg-[var(--bg-base)] overflow-hidden">
              <div
                className="h-full bg-gradient-to-r from-emerald-400 to-amber-400 transition-all"
                style={{ width: `${budgetPct}%` }}
              />
            </div>
            <div className="flex justify-between text-[10.5px] font-mono text-[var(--text-muted)]">
              <span>Spent today: ${spend.toFixed(4)}</span>
              <span>Limit: ${budget.toFixed(2)}</span>
            </div>
          </div>
        </div>

        {/* Immune Ledger + Sentinel Probes & Trend Sparkline */}
        <div className="p-4 rounded-2xl glass-card space-y-3">
          <div className="flex items-center justify-between">
            <span className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
              <Activity className="w-4 h-4 text-emerald-400" />
              Capability Sentinel &amp; Immune Ledger
            </span>
            <span className="font-mono text-[10.5px] text-[var(--text-muted)]">
              Healed: {data?.immune?.total_healed ?? 0}
            </span>
          </div>

          {/* Pure-SVG Sentinel IQ Trend Sparkline */}
          <svg
            viewBox="0 0 400 88"
            aria-label="Sentinel IQ Trend Sparkline"
            className="w-full h-22 rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)]"
          >
            <line x1="12" y1="76" x2="388" y2="76" stroke="rgba(148,163,184,0.18)" strokeWidth="1" />
            <polyline
              fill="none"
              stroke="#34d399"
              strokeWidth="2.5"
              strokeLinecap="round"
              strokeLinejoin="round"
              points={sparklinePts}
            />
          </svg>

          {/* 6 Live Sentinel Probes */}
          <div className="flex flex-wrap gap-1.5">
            {probes.length === 0 ? (
              <span className="text-[11px] text-[var(--text-muted)]">Click Run Sentinel Benchmark to verify all 6 subsystems.</span>
            ) : (
              probes.map((pr) => (
                <span
                  key={pr.name}
                  className={`px-2 py-1 rounded-lg border font-mono text-[10.5px] inline-flex items-center gap-1 ${
                    pr.ok
                      ? "bg-emerald-500/10 border-emerald-400/30 text-emerald-300"
                      : "bg-rose-500/10 border-rose-400/30 text-rose-300"
                  }`}
                >
                  {pr.ok ? <CheckCircle2 className="w-3 h-3" /> : <XCircle className="w-3 h-3" />}
                  {pr.name}
                </span>
              ))
            )}
          </div>

          {/* Recent Healed Incidents */}
          <div className="space-y-1 max-h-28 overflow-y-auto">
            {incidents.length === 0 ? (
              <div className="text-[11px] text-[var(--text-muted)]">Immune ledger nominal — zero unresolved faults.</div>
            ) : (
              incidents.slice(0, 4).map((inc, i) => (
                <div
                  key={i}
                  className="px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[10.5px] text-[var(--text-secondary)] truncate"
                >
                  {String(inc.summary || inc.action || JSON.stringify(inc))}
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
