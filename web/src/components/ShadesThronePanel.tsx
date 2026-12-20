import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  Award,
  ChevronDown,
  ChevronUp,
  Crown,
  Loader2,
  MessageSquare,
  RefreshCw,
  RotateCcw,
  Scale,
  Send,
  ShieldAlert,
  ShieldOff,
  Sparkles,
  Zap,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { ShadeInfo, ShadesStatusResponse, TribunalEdict } from "../types";
import { EntityMedallion, EntitySigil } from "./EntityVisuals";

const SHADE_ORDER = ["reason", "space", "time", "life", "death"] as const;

export function ShadesThronePanel() {
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);

  const [status, setStatus] = useState<ShadesStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [latestEdict, setLatestEdict] = useState<TribunalEdict | null>(null);
  const [decreeGoal, setDecreeGoal] = useState("");
  const [decreeBusy, setDecreeBusy] = useState(false);
  const [edictFilter, setEdictFilter] = useState("");
  const [expandedLedgers, setExpandedLedgers] = useState<Record<string, boolean>>({});
  const [orderTextByShade, setOrderTextByShade] = useState<Record<string, string>>({});
  const [orderReplyByShade, setOrderReplyByShade] = useState<Record<string, string>>({});
  const [stripModal, setStripModal] = useState<{
    shadeId: string;
    authority: string;
    transferTo: string;
    reason: string;
  } | null>(null);
  const [trialModal, setTrialModal] = useState<{
    shadeId: string;
    customChallenge: string;
    result?: string;
    passed?: boolean;
  } | null>(null);
  const [localDecreeResult, setLocalDecreeResult] = useState<{
    goal: string;
    verdict: string;
    stages: Array<Record<string, unknown>>;
  } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.shadesStatus();
      setStatus(res);
      if (res.edicts?.length) setLatestEdict(res.edicts[0]);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runTribunal = async (payload: {
    action: string;
    shade_id?: string;
    authority?: string;
    transfer_to?: string;
    reason?: string;
    custom_challenge?: string;
    enabled?: boolean;
  }) => {
    const key = `${payload.action}:${payload.shade_id || "throne"}`;
    setBusyKey(key);
    try {
      const res = await api.shadeTribunal(payload);
      if (res.status) setStatus(res.status);
      if (res.edict) setLatestEdict(res.edict as unknown as TribunalEdict);
      return res;
    } finally {
      setBusyKey(null);
    }
  };

  const launchDecree = async () => {
    const goal = decreeGoal.trim();
    if (!goal || decreeBusy) return;
    setDecreeBusy(true);
    try {
      const res = await api.issueDecree({ goal });
      setLocalDecreeResult({
        goal: res.goal,
        verdict: res.verdict,
        stages: res.stages || [],
      });
      setDecreeGoal("");
      await load();
    } finally {
      setDecreeBusy(false);
    }
  };

  const sendShadeOrder = async (shade: ShadeInfo) => {
    const task = (orderTextByShade[shade.id] || "").trim();
    if (!task) return;
    setBusyKey(`order:${shade.id}`);
    try {
      const res = await api.invokeShade(shade.id, { task });
      setOrderReplyByShade((p) => ({ ...p, [shade.id]: res.reply || "" }));
      setOrderTextByShade((p) => ({ ...p, [shade.id]: "" }));
      await load();
    } finally {
      setBusyKey(null);
    }
  };

  const shades = status?.shades || {};
  const orderedShades = SHADE_ORDER.map((id) => shades[id]).filter(Boolean);
  const filteredEdicts = (status?.edicts || []).filter(
    (e) => !edictFilter || e.shade_id === edictFilter
  );
  const tokStats = status?.token_optimizer;

  const displayDecree = activeDecree?.stages?.length
    ? { goal: activeDecree.goal, verdict: activeDecree.verdict || "", stages: activeDecree.stages, running: activeDecree.running }
    : localDecreeResult
    ? { ...localDecreeResult, running: false }
    : null;

  return (
    <div className="space-y-5 text-xs">
      {/* 1. Sovereign Crown Header */}
      <div className="p-5 rounded-2xl border border-amber-500/35 bg-gradient-to-br from-[#0e0f17] via-[#0b0c12] to-[#13111c] shadow-lg">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3.5">
            <EntityMedallion entityId="heavenly_principles" size="lg" mood="sovereign_pride" />
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-base font-bold tracking-wide text-amber-300">
                  THE HEAVENLY PRINCIPLES
                </h2>
                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/35">
                  Sovereign Throne
                </span>
              </div>
              <p className="text-[11px] text-[var(--text-secondary)] mt-0.5">
                Unified sovereign will governing the Five Living Shades. Kiri Core retains unrestricted main-chat agency.
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void runTribunal({ action: "toggle_auto", enabled: !status?.auto_tribunal })}
              className={`px-2.5 py-1.5 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1.5 transition ${
                status?.auto_tribunal
                  ? "bg-amber-500/15 border-amber-500/40 text-amber-300"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-muted)]"
              }`}
              title="3 faults → Censure • 5 → Strip • 7 → Exile"
            >
              <Scale className="w-3.5 h-3.5" />
              Auto-Tribunal: {status?.auto_tribunal ? "ON" : "OFF"}
            </button>

            {tokStats && (
              <span className="px-2.5 py-1.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-[11px] inline-flex items-center gap-1.5">
                <Zap className="w-3.5 h-3.5" />
                Token Saver: {tokStats.total_tokens_saved.toLocaleString()} tok (${Number(tokStats.est_usd_saved || 0).toFixed(4)})
              </span>
            )}

            <button
              type="button"
              onClick={() => void load()}
              className="px-2.5 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-amber-500/40 inline-flex items-center gap-1"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
              Refresh
            </button>

            <button
              type="button"
              onClick={() => void runTribunal({ action: "reset_throne" })}
              className="px-2.5 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-rose-500/40 text-[var(--text-secondary)] hover:text-rose-300 inline-flex items-center gap-1"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              Reset Throne
            </button>
          </div>
        </div>

        {/* Issue 5-Shade Sovereign Decree bar */}
        <div className="mt-4 flex flex-col sm:flex-row gap-2">
          <input
            type="text"
            value={decreeGoal}
            onChange={(e) => setDecreeGoal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void launchDecree();
            }}
            placeholder="Issue a 5-Shade Sovereign Decree (Time → Reason → Life → Space → Death)..."
            aria-label="Sovereign Decree goal"
            className="flex-1 px-3 py-2 rounded-xl bg-[#07080d] border border-amber-500/30 focus:border-amber-400 outline-none text-[var(--text-primary)] placeholder:text-[var(--text-muted)]"
          />
          <button
            type="button"
            disabled={decreeBusy || !decreeGoal.trim()}
            onClick={() => void launchDecree()}
            className="px-4 py-2 rounded-xl bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-200 font-semibold inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
          >
            {decreeBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Crown className="w-3.5 h-3.5" />}
            Issue 5-Shade Decree
          </button>
        </div>
      </div>

      {/* 2. Live Edict Proclamation Banner */}
      {latestEdict && (
        <div className="px-4 py-3 rounded-xl border border-amber-500/35 bg-amber-500/8 flex items-center gap-3">
          <Sparkles className="w-4 h-4 text-amber-300 shrink-0" />
          <div className="min-w-0 flex-1">
            <div className="text-[10px] font-semibold uppercase tracking-wider text-amber-300">
              Latest Proclamation • {latestEdict.id}
            </div>
            <div className="text-[var(--text-primary)] truncate">{latestEdict.proclamation}</div>
          </div>
          <span className="text-[10px] text-[var(--text-muted)] shrink-0">{latestEdict.action}</span>
        </div>
      )}

      {/* 3. Five Living Shade Cards */}
      <div className="grid grid-cols-1 lg:grid-cols-2 xl:grid-cols-3 gap-4">
        {orderedShades.map((shade) => {
          const isHighlighted = shadeFilter === shade.id;
          const isExiled = shade.status === "exiled";
          const isExpanded = Boolean(expandedLedgers[shade.id]);
          const topMemory = shade.memories?.[shade.memories.length - 1];
          const strippedEntries = Object.entries(shade.stripped_authorities || {});

          return (
            <div
              key={shade.id}
              className={`rounded-2xl p-4 bg-[#0b0c12] border transition flex flex-col gap-3 ${
                isHighlighted ? "ring-2 ring-amber-400/60" : ""
              }`}
              style={{ borderColor: isExiled ? "#52525b" : `${shade.accent}45` }}
            >
              {/* Card Header */}
              <div className="flex items-start gap-3">
                <EntityMedallion
                  entityId={shade.id}
                  size="lg"
                  status={shade.status}
                  mood={shade.mood_state}
                />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="text-sm font-bold" style={{ color: shade.accent }}>
                      {shade.name}
                    </h3>
                    <span className="px-1.5 py-0.5 rounded text-[9px] uppercase font-bold bg-white/5 border border-white/10 text-[var(--text-secondary)]">
                      {shade.current_tier}
                    </span>
                  </div>
                  <div className="text-[10.5px] text-[var(--text-muted)]">{shade.title}</div>
                  <div className="flex flex-wrap items-center gap-1.5 mt-1.5">
                    <span
                      className={`px-1.5 py-0.5 rounded text-[9.5px] font-semibold uppercase ${
                        shade.status === "active"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : shade.status === "exiled"
                          ? "bg-zinc-700/60 text-zinc-200"
                          : "bg-rose-500/15 text-rose-300"
                      }`}
                    >
                      {shade.status}
                    </span>
                    <span className="px-1.5 py-0.5 rounded text-[9.5px] bg-white/5 text-[var(--text-secondary)]">
                      mood: {shade.mood_state}
                    </span>
                    {shade.error_streak > 0 && (
                      <span className="px-1.5 py-0.5 rounded text-[9.5px] bg-amber-500/15 text-amber-300">
                        streak {shade.error_streak}
                      </span>
                    )}
                  </div>
                </div>
              </div>

              <p className="text-[11px] italic text-[var(--text-secondary)] leading-relaxed">
                &ldquo;{shade.motto}&rdquo;
              </p>

              {/* Psyche Micro-Gauges */}
              <div className="grid grid-cols-2 gap-x-3 gap-y-1.5">
                {[
                  { label: "Merit", val: shade.merit_score, color: "#60a5fa" },
                  { label: "Pride", val: shade.pride, color: "#a78bfa" },
                  { label: "Resentment", val: shade.resentment, color: "#f43f5e" },
                  { label: "Loyalty", val: shade.loyalty, color: "#34d399" },
                ].map((g) => (
                  <div key={g.label}>
                    <div className="flex justify-between text-[10px] text-[var(--text-muted)] mb-0.5">
                      <span>{g.label}</span>
                      <span className="font-mono text-[var(--text-primary)]">{g.val}</span>
                    </div>
                    <div className="h-1.5 rounded-full bg-white/5 overflow-hidden">
                      <div
                        className="h-full rounded-full transition-all"
                        style={{ width: `${Math.max(0, Math.min(100, g.val))}%`, backgroundColor: g.color }}
                      />
                    </div>
                  </div>
                ))}
              </div>

              {/* Directed Rival Affinity Chips */}
              <div className="flex flex-wrap gap-1">
                {Object.entries(shade.bonds || {}).map(([otherId, score]) => (
                  <span
                    key={otherId}
                    className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[10px] border ${
                      score >= 15
                        ? "bg-emerald-500/10 border-emerald-500/25 text-emerald-300"
                        : score <= -15
                        ? "bg-rose-500/10 border-rose-500/25 text-rose-300"
                        : "bg-white/5 border-white/10 text-[var(--text-muted)]"
                    }`}
                  >
                    <EntitySigil entityId={otherId} size={12} />
                    {score >= 0 ? `+${score}` : score}
                  </span>
                ))}
              </div>

              {/* Interactive Authority Chips */}
              <div className="space-y-1">
                <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                  Authorities (click to strip/restore)
                </div>
                <div className="flex flex-wrap gap-1">
                  {shade.authorities.map((auth) => {
                    const holder = shade.stripped_authorities?.[auth];
                    if (holder) {
                      return (
                        <button
                          key={auth}
                          type="button"
                          onClick={() => void runTribunal({ action: "grant", shade_id: shade.id, authority: auth, reason: "Restored by Throne" })}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-500/10 border border-rose-500/35 text-rose-300 line-through text-[10px]"
                          title={`Stripped — held by ${holder}. Click to restore.`}
                        >
                          <ShieldOff className="w-2.5 h-2.5" />
                          {auth}
                          <EntitySigil entityId={holder} size={11} />
                        </button>
                      );
                    }
                    return (
                      <button
                        key={auth}
                        type="button"
                        onClick={() =>
                          setStripModal({
                            shadeId: shade.id,
                            authority: auth,
                            transferTo: "heavenly_principles",
                            reason: "",
                          })
                        }
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px] hover:bg-rose-500/15 hover:border-rose-400/50 transition"
                        style={{
                          borderColor: `${shade.accent}40`,
                          backgroundColor: `${shade.accent}12`,
                          color: "var(--text-primary)",
                        }}
                      >
                        {auth}
                      </button>
                    );
                  })}
                  {shade.granted_authorities.map((auth) => (
                    <span
                      key={`g:${auth}`}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-amber-500/15 border border-amber-400/40 text-amber-200 text-[10px]"
                    >
                      + {auth}
                    </span>
                  ))}
                </div>
                {strippedEntries.length > 0 && (
                  <div className="text-[10px] text-rose-300/90 flex items-center gap-1">
                    <AlertTriangle className="w-3 h-3" />
                    {strippedEntries.length} stripped authorit{strippedEntries.length === 1 ? "y" : "ies"}
                  </div>
                )}
              </div>

              {/* Memory Ledger Drawer */}
              <div className="rounded-lg bg-white/[0.03] border border-white/10 p-2">
                <button
                  type="button"
                  onClick={() => setExpandedLedgers((p) => ({ ...p, [shade.id]: !p[shade.id] }))}
                  className="w-full flex items-center justify-between text-[10px] text-[var(--text-secondary)]"
                >
                  <span className="truncate">
                    {topMemory ? `[${topMemory.kind}] ${topMemory.summary}` : "Ledger empty"}
                  </span>
                  {isExpanded ? <ChevronUp className="w-3 h-3 shrink-0" /> : <ChevronDown className="w-3 h-3 shrink-0" />}
                </button>
                {isExpanded && (
                  <div className="mt-2 pt-2 border-t border-white/10 space-y-1.5 max-h-36 overflow-y-auto">
                    {[...(shade.memories || [])].reverse().map((m) => (
                      <div key={m.id} className="text-[10px] text-[var(--text-secondary)]">
                        <span className={m.kind === "grievance" ? "text-rose-300" : m.kind === "redemption" ? "text-emerald-300" : "text-amber-300"}>
                          [{m.kind}{m.pinned ? " ★" : ""}]
                        </span>{" "}
                        {m.summary}
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {/* Direct Order Input */}
              <div className="flex gap-1.5">
                <input
                  type="text"
                  value={orderTextByShade[shade.id] || ""}
                  onChange={(e) => setOrderTextByShade((p) => ({ ...p, [shade.id]: e.target.value }))}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void sendShadeOrder(shade);
                  }}
                  placeholder={`Order ${shade.name}...`}
                  className="flex-1 min-w-0 px-2.5 py-1.5 rounded-lg bg-[#07080d] border border-white/10 text-[11px] outline-none focus:border-amber-400/50"
                />
                <button
                  type="button"
                  disabled={busyKey === `order:${shade.id}` || !(orderTextByShade[shade.id] || "").trim()}
                  onClick={() => void sendShadeOrder(shade)}
                  className="px-2.5 py-1.5 rounded-lg bg-white/10 hover:bg-white/15 disabled:opacity-40"
                  title={`Send order to ${shade.name}`}
                >
                  {busyKey === `order:${shade.id}` ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
                </button>
              </div>
              {orderReplyByShade[shade.id] && (
                <div className="p-2 rounded-lg bg-black/40 border border-white/10 text-[10.5px] text-[var(--text-secondary)]">
                  {orderReplyByShade[shade.id]}
                </div>
              )}

              {/* Tribunal Action Bar */}
              <div className="flex flex-wrap gap-1.5 pt-1 border-t border-white/5">
                <button
                  type="button"
                  onClick={() => injectComposerPrompt(`@${shade.alias} `)}
                  className="px-2 py-1 rounded-md bg-white/5 hover:bg-white/10 text-[10px]"
                >
                  Summon
                </button>
                <button
                  type="button"
                  onClick={() => openCelestiaTab("conclaves", shade.id)}
                  className="px-2 py-1 rounded-md bg-white/5 hover:bg-white/10 text-[10px] inline-flex items-center gap-1"
                >
                  <MessageSquare className="w-2.5 h-2.5" />
                  Meetings
                </button>
                <button
                  type="button"
                  onClick={() => void runTribunal({ action: "commend", shade_id: shade.id, reason: "Exemplary service" })}
                  className="px-2 py-1 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-300 text-[10px] inline-flex items-center gap-1"
                >
                  <Award className="w-2.5 h-2.5" />
                  Commend
                </button>
                <button
                  type="button"
                  onClick={() => void runTribunal({ action: "censure", shade_id: shade.id, reason: "Discipline demanded" })}
                  className="px-2 py-1 rounded-md bg-amber-500/15 hover:bg-amber-500/25 text-amber-300 text-[10px]"
                >
                  Censure
                </button>
                {isExiled ? (
                  <button
                    type="button"
                    onClick={() => void runTribunal({ action: "pardon", shade_id: shade.id, reason: "Sovereign grace" })}
                    className="px-2 py-1 rounded-md bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-200 text-[10px]"
                  >
                    Pardon
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => void runTribunal({ action: "exile", shade_id: shade.id, reason: "Cast from Throne" })}
                    className="px-2 py-1 rounded-md bg-rose-500/15 hover:bg-rose-500/25 text-rose-300 text-[10px]"
                  >
                    Exile
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setTrialModal({ shadeId: shade.id, customChallenge: "" })}
                  className="px-2 py-1 rounded-md bg-violet-500/15 hover:bg-violet-500/25 text-violet-300 text-[10px] inline-flex items-center gap-1"
                >
                  <ShieldAlert className="w-2.5 h-2.5" />
                  Trial
                </button>
              </div>
            </div>
          );
        })}
      </div>

      {/* 4. Sovereign Decree Theatre */}
      {displayDecree && (
        <div className="p-4 rounded-2xl border border-amber-500/35 bg-[#0b0c12] space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 font-semibold text-amber-300">
              <Crown className="w-4 h-4" />
              Sovereign Decree Theatre — {displayDecree.goal}
            </div>
            {displayDecree.running && <Loader2 className="w-4 h-4 animate-spin text-amber-300" />}
          </div>
          <div className="space-y-2">
            {displayDecree.stages.map((st, i) => {
              const sid = String(st.shade_id || "");
              const isTakeover = Boolean(st.exiled_takeover);
              return (
                <div
                  key={`${sid}-${i}`}
                  className={`p-3 rounded-xl border ${
                    isTakeover
                      ? "bg-amber-500/10 border-amber-500/40"
                      : "bg-white/[0.03] border-white/10"
                  }`}
                >
                  <div className="flex items-center gap-2 mb-1">
                    <EntityMedallion entityId={isTakeover ? "heavenly_principles" : sid} size="sm" />
                    <span className="font-semibold text-[var(--text-primary)]">
                      {String(st.name || sid)}
                    </span>
                    <span className="text-[10px] text-[var(--text-muted)]">
                      {String(st.mood_state || "")}
                    </span>
                    {Number(st.tool_calls || 0) > 0 && (
                      <span className="ml-auto px-1.5 py-0.5 rounded bg-white/10 text-[9.5px]">
                        {String(st.tool_calls)} tools
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-[var(--text-secondary)] whitespace-pre-wrap">
                    {String(st.text || "")}
                  </p>
                </div>
              );
            })}
          </div>
          {displayDecree.verdict && (
            <div className="p-2.5 rounded-lg bg-amber-500/10 border border-amber-500/35 text-amber-200 text-[11px] font-medium">
              {displayDecree.verdict}
            </div>
          )}
        </div>
      )}

      {/* 5. Tribunal Edict Audit Trail */}
      <div className="p-4 rounded-2xl border border-white/10 bg-[#0b0c12] space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="font-semibold text-[var(--text-primary)]">Tribunal Edict Audit Trail</div>
          <div className="flex flex-wrap gap-1">
            <button
              type="button"
              onClick={() => setEdictFilter("")}
              className={`px-2 py-0.5 rounded-md text-[10px] border ${
                !edictFilter ? "bg-amber-500/20 border-amber-400/50 text-amber-200" : "border-white/10 text-[var(--text-muted)]"
              }`}
            >
              All
            </button>
            {SHADE_ORDER.map((sid) => (
              <button
                key={sid}
                type="button"
                onClick={() => setEdictFilter(sid)}
                className={`px-2 py-0.5 rounded-md text-[10px] border inline-flex items-center gap-1 ${
                  edictFilter === sid ? "bg-amber-500/20 border-amber-400/50 text-amber-200" : "border-white/10 text-[var(--text-muted)]"
                }`}
              >
                <EntitySigil entityId={sid} size={11} />
                {shades[sid]?.name || sid}
              </button>
            ))}
          </div>
        </div>
        <div className="space-y-1.5 max-h-64 overflow-y-auto">
          {filteredEdicts.length === 0 ? (
            <div className="text-[var(--text-muted)] py-4 text-center">No Edicts issued yet.</div>
          ) : (
            filteredEdicts.map((e) => (
              <div key={e.id} className="p-2.5 rounded-lg bg-white/[0.02] border border-white/5 flex items-start gap-2.5">
                <EntitySigil entityId={e.shade_id || "heavenly_principles"} size={14} className="mt-0.5 shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="text-[11px] text-[var(--text-primary)]">{e.proclamation}</div>
                  <div className="text-[9.5px] text-[var(--text-muted)] mt-0.5">
                    {e.id} • {e.action} • {e.ts}
                  </div>
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Strip / Transfer Modal */}
      {stripModal && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="w-full max-w-md p-5 rounded-2xl bg-[#0e0f17] border border-amber-500/40 space-y-3">
            <h4 className="font-bold text-amber-300">
              Revoke [{stripModal.authority}] from {shades[stripModal.shadeId]?.name}
            </h4>
            <div className="space-y-1">
              <label className="text-[10.5px] text-[var(--text-muted)]">Transfer Holder</label>
              <select
                value={stripModal.transferTo}
                onChange={(e) => setStripModal({ ...stripModal, transferTo: e.target.value })}
                className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
              >
                <option value="heavenly_principles">Hold at The Heavenly Principles</option>
                {SHADE_ORDER.filter((s) => s !== stripModal.shadeId).map((sid) => (
                  <option key={sid} value={sid}>
                    Transfer to {shades[sid]?.name || sid} (Rivalry Escalation)
                  </option>
                ))}
              </select>
            </div>
            <input
              type="text"
              value={stripModal.reason}
              onChange={(e) => setStripModal({ ...stripModal, reason: e.target.value })}
              placeholder="Reason for revocation..."
              className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setStripModal(null)}
                className="px-3 py-1.5 rounded-lg bg-white/5 hover:bg-white/10"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={async () => {
                  const m = stripModal;
                  setStripModal(null);
                  await runTribunal({
                    action: "strip",
                    shade_id: m.shadeId,
                    authority: m.authority,
                    transfer_to: m.transferTo,
                    reason: m.reason || "Revoked by Sovereign decree",
                  });
                }}
                className="px-3 py-1.5 rounded-lg bg-rose-500/25 border border-rose-400/50 text-rose-200 font-semibold"
              >
                Revoke Authority
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Redemption Trial Modal */}
      {trialModal && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="w-full max-w-md p-5 rounded-2xl bg-[#0e0f17] border border-violet-500/40 space-y-3">
            <h4 className="font-bold text-violet-300">
              Redemption Trial — {shades[trialModal.shadeId]?.name}
            </h4>
            <p className="text-[11px] text-[var(--text-secondary)]">
              Leave blank to run the built-in domain verification probe, or specify a custom challenge.
            </p>
            <textarea
              rows={3}
              value={trialModal.customChallenge}
              onChange={(e) => setTrialModal({ ...trialModal, customChallenge: e.target.value })}
              placeholder="Optional custom verification challenge..."
              className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
            />
            {trialModal.result && (
              <div
                className={`p-2.5 rounded-lg text-[11px] border ${
                  trialModal.passed
                    ? "bg-emerald-500/15 border-emerald-400/40 text-emerald-200"
                    : "bg-amber-500/15 border-amber-400/40 text-amber-200"
                }`}
              >
                {trialModal.result}
              </div>
            )}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setTrialModal(null)}
                className="px-3 py-1.5 rounded-lg bg-white/5 hover:bg-white/10"
              >
                Close
              </button>
              <button
                type="button"
                onClick={async () => {
                  const res = await runTribunal({
                    action: "redemption_trial",
                    shade_id: trialModal.shadeId,
                    custom_challenge: trialModal.customChallenge || undefined,
                  });
                  const tr = (res?.trial_result || {}) as Record<string, unknown>;
                  setTrialModal((p) =>
                    p
                      ? {
                          ...p,
                          passed: Boolean(tr.passed),
                          result: tr.offline_deferred
                            ? `Deferred (offline): ${String(tr.failure_reason || "")}`
                            : tr.passed
                            ? `PASSED: ${String(tr.reason || "Standing renewed")}`
                            : `FAILED: ${String(tr.failure_reason || "Penalties remain")}`,
                        }
                      : null
                  );
                }}
                className="px-3 py-1.5 rounded-lg bg-violet-500/25 border border-violet-400/50 text-violet-200 font-semibold"
              >
                Run Trial
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
