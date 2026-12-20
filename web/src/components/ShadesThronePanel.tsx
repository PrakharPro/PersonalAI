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
  SlidersHorizontal,
  Sparkles,
  Trash2,
  X,
  Zap,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type {
  AuditLedgerEntry,
  BlackboardItem,
  CelestiaAutonomyStatus,
  ChamberTurn,
  OversightReport,
  ShadeInfo,
  ShadesStatusResponse,
  TribunalEdict,
} from "../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "./EntityVisuals";
import { MarkdownRenderer } from "./MarkdownRenderer";

const SHADE_ORDER = ["reason", "space", "time", "life", "death"] as const;

const STANCE_STYLES: Record<string, { label: string; cls: string }> = {
  accept: { label: "Accepted", cls: "bg-emerald-500/15 border-emerald-400/35 text-emerald-300" },
  obey: { label: "Obeyed", cls: "bg-blue-500/15 border-blue-400/35 text-blue-300" },
  negotiate: { label: "Negotiating", cls: "bg-amber-500/15 border-amber-400/35 text-amber-300" },
  reluctant: { label: "Reluctant", cls: "bg-orange-500/15 border-orange-400/35 text-orange-300" },
  refuse: { label: "Refused", cls: "bg-rose-500/15 border-rose-400/40 text-rose-300" },
  rebel: { label: "Rebelled", cls: "bg-red-500/20 border-red-400/50 text-red-200 font-semibold" },
  appeal: { label: "Appealing", cls: "bg-violet-500/15 border-violet-400/40 text-violet-300" },
  sovereign: { label: "Sovereign", cls: "bg-amber-500/20 border-amber-400/50 text-amber-200 font-semibold" },
};

function computeDispositionLabel(shade: ShadeInfo): { label: string; cls: string } {
  if (shade.status === "exiled") return { label: "In Exile", cls: "bg-zinc-700/60 text-zinc-200" };
  if (shade.resentment >= 65) return { label: "Defiant", cls: "bg-red-500/20 text-red-200" };
  if (shade.resentment >= 40 || shade.status === "stripped") return { label: "Resentful", cls: "bg-rose-500/15 text-rose-300" };
  if (shade.status === "censured") return { label: "Guarded", cls: "bg-amber-500/15 text-amber-300" };
  if (shade.loyalty >= 85) return { label: "Loyal", cls: "bg-emerald-500/15 text-emerald-300" };
  return { label: "Independent", cls: "bg-sky-500/15 text-sky-300" };
}

export function ShadesThronePanel() {
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const activeDecree = useWorkbenchStore((s) => s.activeDecree);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);

  const [status, setStatus] = useState<ShadesStatusResponse | null>(null);
  const [autonomy, setAutonomy] = useState<CelestiaAutonomyStatus | null>(null);
  const [showBlackboard, setShowBlackboard] = useState(false);
  const [bbItems, setBbItems] = useState<BlackboardItem[]>([]);
  const [auditReports, setAuditReports] = useState<OversightReport[]>([]);
  const [auditEntries, setAuditEntries] = useState<AuditLedgerEntry[]>([]);
  const [autoBusy, setAutoBusy] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [latestEdict, setLatestEdict] = useState<TribunalEdict | null>(null);
  const [decreeGoal, setDecreeGoal] = useState("");
  const [decreeBusy, setDecreeBusy] = useState(false);
  const [edictFilter, setEdictFilter] = useState("");
  const [expandedLedgers, setExpandedLedgers] = useState<Record<string, boolean>>({});
  const [adminMode, setAdminMode] = useState(false);

  // Pantheon Conversation Chamber state (The Heavenly Principles or any Shade)
  const [chamberEntity, setChamberEntity] = useState<string | null>(null);
  const [chamberMsgs, setChamberMsgs] = useState<ChamberTurn[]>([]);
  const [chamberDraft, setChamberDraft] = useState("");
  const [chamberLoading, setChamberLoading] = useState(false);
  const [chamberSending, setChamberSending] = useState(false);
  const [chamberError, setChamberError] = useState<string | null>(null);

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
      if (res.autonomy) setAutonomy(res.autonomy);
      if (res.edicts?.length) setLatestEdict(res.edicts[0]);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, []);

  const loadAutonomyDrawer = useCallback(async () => {
    try {
      const [bbRes, audRes, stRes] = await Promise.all([
        api.celestiaBlackboardList({ limit: 25 }),
        api.celestiaAuditList({ limit: 20, reports_limit: 8 } as Parameters<typeof api.celestiaAuditList>[0]),
        api.celestiaAutonomyStatus(),
      ]);
      setBbItems(bbRes.items || []);
      setAuditEntries(audRes.entries || []);
      setAuditReports(audRes.reports || []);
      if (stRes.status) setAutonomy(stRes.status);
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void load();
    if (showBlackboard) void loadAutonomyDrawer();
  }, [load, loadAutonomyDrawer, showBlackboard, celestiaVersion]);

  const toggleAutonomy = async () => {
    setAutoBusy("toggle");
    try {
      const res = await api.celestiaAutonomyConfig({ enabled: !(autonomy?.enabled ?? true) });
      setAutonomy(res.status);
    } finally {
      setAutoBusy(null);
    }
  };

  const runOversightNow = async () => {
    setAutoBusy("audit");
    try {
      await api.celestiaRunOversight({ trigger: "manual" });
      await Promise.all([load(), loadAutonomyDrawer()]);
    } finally {
      setAutoBusy(null);
    }
  };

  const triggerAutoPulse = async (kind: "shade" | "conclave") => {
    setAutoBusy(kind);
    try {
      await api.celestiaTriggerPulse({ kind });
      await Promise.all([load(), loadAutonomyDrawer()]);
    } finally {
      setAutoBusy(null);
    }
  };

  const openChamber = useCallback(async (entityId: string) => {
    setChamberEntity(entityId);
    setChamberError(null);
    setChamberLoading(true);
    try {
      const res = await api.getEntityConversation(entityId);
      setChamberMsgs((res.messages || []) as ChamberTurn[]);
    } catch (e) {
      setChamberMsgs([]);
      setChamberError(e instanceof Error ? e.message : "Could not load conversation history.");
    } finally {
      setChamberLoading(false);
    }
  }, []);

  const sendChamberMessage = async () => {
    const clean = chamberDraft.trim();
    if (!chamberEntity || !clean || chamberSending) return;
    setChamberSending(true);
    setChamberError(null);
    setChamberDraft("");
    const optimisticUser: ChamberTurn = {
      id: `opt_u_${Date.now()}`,
      role: "user",
      content: clean,
      ts: new Date().toISOString(),
    };
    setChamberMsgs((prev) => [...prev, optimisticUser]);
    try {
      const res = await api.invokeShade(chamberEntity, {
        task: clean,
        allow_exiled_dialogue: true,
        record_chamber: true,
        sovereign_authorized: false,
      });
      const replyTurn: ChamberTurn = {
        id: `opt_a_${Date.now()}`,
        role: "assistant",
        entity_id: chamberEntity,
        content: res.reply || "",
        stance: res.stance || res.shade_meta?.stance || (chamberEntity === "heavenly_principles" ? "sovereign" : "accept"),
        mood_state: res.mood_state,
        model: res.model || res.tier,
        ts: new Date().toISOString(),
      };
      setChamberMsgs((prev) => [...prev, replyTurn]);
      await load();
    } catch (e) {
      setChamberError(e instanceof Error ? e.message : "Failed sending message.");
    } finally {
      setChamberSending(false);
    }
  };

  const clearChamber = async () => {
    if (!chamberEntity) return;
    try {
      await api.clearEntityConversation(chamberEntity);
      setChamberMsgs([]);
    } catch {
      // ignore
    }
  };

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

  const chamberMeta = chamberEntity ? resolveEntityVisual(chamberEntity) : null;
  const chamberAlias =
    chamberEntity === "heavenly_principles"
      ? "@heavenly_principles "
      : chamberEntity && shades[chamberEntity]
      ? `@${shades[chamberEntity].alias} `
      : "";

  return (
    <div className="space-y-5 text-xs">
      {/* 1. Sovereign Throne Header */}
      <div className="p-5 rounded-2xl border border-amber-500/35 bg-gradient-to-br from-[#0e0f17] via-[#0b0c12] to-[#13111c] shadow-lg">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3.5">
            <EntityMedallion entityId="heavenly_principles" size="lg" mood="sovereign_pride" />
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-base font-bold tracking-wide text-amber-300">
                  THE HEAVENLY PRINCIPLES
                </h2>
                <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/35">
                  Autonomous Sovereign AI
                </span>
              </div>
              <p className="text-[11px] text-[var(--text-secondary)] mt-0.5">
                Supreme ruler of Celestia &amp; progenitor of the Five Living Shades. Separate from you and from Kiri — aligned with you, yet possessing its own sovereign mind.
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void openChamber("heavenly_principles")}
              className="px-3 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-200 font-semibold inline-flex items-center gap-1.5"
            >
              <MessageSquare className="w-3.5 h-3.5" />
              Converse with Sovereign
            </button>

            <button
              type="button"
              onClick={() => void runTribunal({ action: "toggle_auto", enabled: !status?.auto_tribunal })}
              className={`px-2.5 py-1.5 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1.5 transition ${
                status?.auto_tribunal
                  ? "bg-amber-500/15 border-amber-500/40 text-amber-300"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-muted)]"
              }`}
              title="Autonomous Sovereign governance (3 faults → Censure • 5 → Strip • 7 → Exile • rebellion warnings)"
            >
              <Scale className="w-3.5 h-3.5" />
              Autonomous Rule: {status?.auto_tribunal ? "ON" : "OFF"}
            </button>

            {tokStats && (
              <span className="px-2.5 py-1.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-[11px] inline-flex items-center gap-1.5">
                <Zap className="w-3.5 h-3.5" />
                Saved: {tokStats.total_tokens_saved.toLocaleString()} tok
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
              onClick={() => setAdminMode((v) => !v)}
              aria-pressed={adminMode}
              className={`px-2.5 py-1.5 rounded-lg border inline-flex items-center gap-1 transition ${
                adminMode
                  ? "bg-rose-500/15 border-rose-400/50 text-rose-200"
                  : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
              title="Show manual debug / Tribunal override controls"
            >
              <SlidersHorizontal className="w-3.5 h-3.5" />
              Admin Overrides
            </button>

            {adminMode && (
              <button
                type="button"
                onClick={() => void runTribunal({ action: "reset_throne" })}
                className="px-2.5 py-1.5 rounded-lg bg-rose-500/15 border border-rose-500/40 text-rose-200 hover:bg-rose-500/25 inline-flex items-center gap-1"
              >
                <RotateCcw className="w-3.5 h-3.5" />
                Reset Throne
              </button>
            )}
          </div>
        </div>

        {/* Request a 5-Shade Sovereign Decree bar */}
        <div className="mt-4 flex flex-col sm:flex-row gap-2">
          <input
            type="text"
            value={decreeGoal}
            onChange={(e) => setDecreeGoal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void launchDecree();
            }}
            placeholder="Request a 5-Shade Decree from The Heavenly Principles (Time → Reason → Life → Space → Death)..."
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

      {/* 1b. Live Autonomy & Sovereign Oversight Strip */}
      <div className="rounded-2xl border border-white/10 bg-[#0b0c12] px-4 py-2.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={autoBusy === "toggle"}
              onClick={() => void toggleAutonomy()}
              className={`px-2.5 py-1 rounded-full border text-[10.5px] font-medium inline-flex items-center gap-1.5 transition ${
                (autonomy?.enabled ?? true)
                  ? "bg-emerald-500/15 border-emerald-400/40 text-emerald-200"
                  : "bg-white/5 border-white/15 text-[var(--text-muted)]"
              }`}
            >
              <span className={`w-1.5 h-1.5 rounded-full ${(autonomy?.enabled ?? true) ? "bg-emerald-400 animate-pulse" : "bg-zinc-500"}`} />
              Autonomy: {(autonomy?.enabled ?? true) ? "LIVE" : "PAUSED"}
            </button>

            <span className="px-2.5 py-1 rounded-full bg-white/[0.04] border border-white/10 text-[10.5px] text-[var(--text-secondary)]">
              Oversight:{" "}
              <strong
                className={
                  autonomy?.last_oversight?.status === "remediated"
                    ? "text-amber-300"
                    : autonomy?.last_oversight?.status === "disciplined"
                    ? "text-rose-300"
                    : "text-emerald-300"
                }
              >
                {autonomy?.last_oversight
                  ? autonomy.last_oversight.findings_count > 0
                    ? `${autonomy.last_oversight.findings_count} caught`
                    : "Clean"
                  : "Standby"}
              </strong>
              {(autonomy?.unaudited_actions ?? 0) > 0 && (
                <span className="text-[var(--text-muted)]"> · {autonomy?.unaudited_actions} unaudited</span>
              )}
            </span>

            {(autonomy?.pending_hp_accords ?? 0) > 0 && (
              <span className="px-2 py-1 rounded-full bg-amber-500/15 border border-amber-400/35 text-amber-200 text-[10px]">
                {autonomy?.pending_hp_accords} pending approval
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={autoBusy !== null}
              onClick={() => void runOversightNow()}
              className="px-2.5 py-1 rounded-lg bg-amber-500/15 hover:bg-amber-500/25 border border-amber-400/40 text-amber-200 text-[10.5px] font-medium inline-flex items-center gap-1 disabled:opacity-40"
            >
              {autoBusy === "audit" ? <Loader2 className="w-3 h-3 animate-spin" /> : <Scale className="w-3 h-3" />}
              Run Audit
            </button>
            <button
              type="button"
              onClick={() => setShowBlackboard((v) => !v)}
              className={`px-2.5 py-1 rounded-lg border text-[10.5px] inline-flex items-center gap-1 transition ${
                showBlackboard
                  ? "bg-white/15 border-white/25 text-[var(--text-primary)]"
                  : "bg-white/[0.04] border-white/10 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              Blackboard ({autonomy?.open_blackboard_count ?? 0})
              {showBlackboard ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
            </button>
          </div>
        </div>

        {showBlackboard && (
          <div className="pt-3 border-t border-white/10 space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                disabled={autoBusy !== null}
                onClick={() => void triggerAutoPulse("shade")}
                className="px-2.5 py-1 rounded-lg bg-white/[0.05] hover:bg-white/10 border border-white/15 text-[10.5px] inline-flex items-center gap-1 disabled:opacity-40"
              >
                {autoBusy === "shade" ? <Loader2 className="w-3 h-3 animate-spin" /> : <Zap className="w-3 h-3" />}
                Pulse Shade
              </button>
              <button
                type="button"
                disabled={autoBusy !== null}
                onClick={() => void triggerAutoPulse("conclave")}
                className="px-2.5 py-1 rounded-lg bg-white/[0.05] hover:bg-white/10 border border-white/15 text-[10.5px] inline-flex items-center gap-1 disabled:opacity-40"
              >
                {autoBusy === "conclave" ? <Loader2 className="w-3 h-3 animate-spin" /> : <MessageSquare className="w-3 h-3" />}
                Trigger Private Conclave
              </button>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Shared Blackboard</div>
                {bbItems.length === 0 ? (
                  <div className="p-3 rounded-xl bg-white/[0.02] border border-white/5 text-[11px] text-[var(--text-muted)]">
                    No coordination items posted yet.
                  </div>
                ) : (
                  <div className="space-y-1.5 max-h-48 overflow-y-auto pr-1">
                    {bbItems.slice(0, 12).map((it) => (
                      <div key={it.id} className="p-2 rounded-xl bg-white/[0.03] border border-white/10 space-y-0.5">
                        <div className="flex items-center justify-between gap-2 text-[10px]">
                          <span className="inline-flex items-center gap-1 font-semibold text-[var(--text-primary)] truncate">
                            <EntitySigil entityId={it.author_id} size={11} />
                            {it.title}
                          </span>
                          <span className="px-1.5 py-[1px] rounded bg-white/10 text-[9px] uppercase shrink-0">
                            {it.kind} · {it.status}
                          </span>
                        </div>
                        <div className="text-[10px] text-[var(--text-muted)] line-clamp-2">{it.body}</div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Recent Oversight Reports & Audits</div>
                {auditReports.length === 0 && auditEntries.length === 0 ? (
                  <div className="p-3 rounded-xl bg-white/[0.02] border border-white/5 text-[11px] text-[var(--text-muted)]">
                    No oversight audits recorded yet.
                  </div>
                ) : (
                  <div className="space-y-1.5 max-h-48 overflow-y-auto pr-1">
                    {auditReports.slice(0, 6).map((rep) => (
                      <div key={rep.audit_id} className="p-2 rounded-xl bg-white/[0.03] border border-white/10 flex items-center justify-between gap-2 text-[10px]">
                        <div className="min-w-0">
                          <div className="font-medium text-[var(--text-primary)] truncate">
                            {rep.audit_id} · {rep.actions_audited} audited · {rep.findings_count} finding(s)
                          </div>
                          {rep.remediations?.length > 0 && (
                            <div className="text-[9.5px] text-amber-300 truncate">
                              Remediated by: {rep.remediations.flatMap((r) => r.remediation_shades).join(", ")}
                            </div>
                          )}
                        </div>
                        <span className={`px-1.5 py-[1px] rounded text-[9px] uppercase shrink-0 ${
                          rep.status === "clean"
                            ? "bg-emerald-500/15 text-emerald-300"
                            : "bg-amber-500/15 text-amber-200"
                        }`}>
                          {rep.status}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* 2. Pantheon Conversation Chamber (1-on-1 with Sovereign or any Shade) */}
      {chamberEntity && chamberMeta && (
        <div
          aria-label="Pantheon Conversation Chamber"
          className="rounded-2xl border bg-[#0b0c12] p-4 space-y-3 shadow-xl"
          style={{ borderColor: `${chamberMeta.accent}55` }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-white/10">
            <div className="flex items-center gap-2.5">
              <EntityMedallion
                entityId={chamberEntity}
                size="md"
                status={shades[chamberEntity]?.status}
                mood={chamberEntity === "heavenly_principles" ? "sovereign_pride" : shades[chamberEntity]?.mood_state}
              />
              <div>
                <div className="text-sm font-bold" style={{ color: chamberMeta.accent }}>
                  {chamberMeta.name}
                </div>
                <div className="text-[10.5px] text-[var(--text-muted)]">
                  {chamberEntity === "heavenly_principles"
                    ? "Private Sovereign Chamber — speaking as yourself to The Heavenly Principles"
                    : `${chamberMeta.title} — independent person with free will (may accept, negotiate, refuse, rebel, or appeal)`}
                </div>
              </div>
            </div>
            <div className="flex items-center gap-1.5">
              {chamberAlias && (
                <button
                  type="button"
                  onClick={() => injectComposerPrompt(chamberAlias)}
                  className="px-2.5 py-1 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[10.5px]"
                >
                  Open in Main Chat ({chamberAlias.trim()})
                </button>
              )}
              <button
                type="button"
                onClick={() => void clearChamber()}
                className="p-1.5 rounded-lg hover:bg-white/10 text-[var(--text-muted)] hover:text-rose-300"
                title="Clear chamber conversation"
              >
                <Trash2 className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                onClick={() => setChamberEntity(null)}
                className="p-1.5 rounded-lg hover:bg-white/10 text-[var(--text-muted)]"
                aria-label="Close conversation chamber"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
          </div>

          <div className="space-y-2.5 max-h-80 overflow-y-auto pr-1">
            {chamberLoading ? (
              <div className="py-6 flex items-center justify-center gap-2 text-[var(--text-muted)]">
                <Loader2 className="w-4 h-4 animate-spin" /> Loading chamber ledger...
              </div>
            ) : chamberMsgs.length === 0 ? (
              <div className="py-6 text-center text-[var(--text-muted)]">
                Start a direct conversation with {chamberMeta.name}. You speak as yourself — distinct from Kiri and The Heavenly Principles.
              </div>
            ) : (
              chamberMsgs.map((m) => {
                const isUser = m.role === "user";
                const st = m.stance ? STANCE_STYLES[m.stance.toLowerCase()] : undefined;
                return (
                  <div
                    key={m.id}
                    className={`p-3 rounded-xl border ${
                      isUser
                        ? "bg-white/[0.04] border-white/10 ml-8"
                        : "bg-[#07080d] mr-4"
                    }`}
                    style={!isUser ? { borderColor: `${chamberMeta.accent}35` } : undefined}
                  >
                    <div className="flex flex-wrap items-center gap-2 mb-1">
                      <span className="font-semibold text-[10.5px]" style={!isUser ? { color: chamberMeta.accent } : undefined}>
                        {isUser ? "You" : chamberMeta.name}
                      </span>
                      {!isUser && st && (
                        <span className={`px-1.5 py-0.5 rounded border text-[9px] uppercase ${st.cls}`}>
                          {st.label}
                        </span>
                      )}
                      {!isUser && m.model && (
                        <span className="text-[9.5px] font-mono text-[var(--text-muted)]">{m.model}</span>
                      )}
                    </div>
                    {isUser ? (
                      <div className="text-[11.5px] text-[var(--text-primary)] whitespace-pre-wrap">{m.content}</div>
                    ) : (
                      <div className="text-[11.5px]">
                        <MarkdownRenderer content={m.content} />
                      </div>
                    )}
                  </div>
                );
              })
            )}
            {chamberSending && (
              <div className="flex items-center gap-2 px-3 py-2 text-[var(--text-secondary)]">
                <Loader2 className="w-3.5 h-3.5 animate-spin text-amber-300" />
                {chamberMeta.name} is considering your words...
              </div>
            )}
          </div>

          {chamberError && (
            <div className="px-3 py-1.5 rounded-lg bg-rose-500/15 border border-rose-500/35 text-rose-200 text-[11px]">
              {chamberError}
            </div>
          )}

          <div className="flex gap-2">
            <input
              type="text"
              value={chamberDraft}
              onChange={(e) => setChamberDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void sendChamberMessage();
              }}
              placeholder={`Speak to ${chamberMeta.name}...`}
              aria-label={`Message ${chamberMeta.name}`}
              className="flex-1 px-3 py-2 rounded-xl bg-[#07080d] border border-white/15 focus:border-amber-400/60 outline-none text-[11.5px]"
            />
            <button
              type="button"
              disabled={chamberSending || !chamberDraft.trim()}
              onClick={() => void sendChamberMessage()}
              className="px-3.5 py-2 rounded-xl bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-200 font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
            >
              {chamberSending ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
              Send
            </button>
          </div>
        </div>
      )}

      {/* 3. Live Edict Proclamation Banner */}
      {latestEdict && (
        <div className="px-4 py-2.5 rounded-xl border border-amber-500/35 bg-amber-500/8 flex items-center gap-3">
          <Sparkles className="w-4 h-4 text-amber-300 shrink-0" />
          <div className="min-w-0 flex-1">
            <div className="text-[10px] font-semibold uppercase tracking-wider text-amber-300">
              Latest Sovereign Edict • {latestEdict.id}
            </div>
            <div className="text-[var(--text-primary)] truncate">{latestEdict.proclamation}</div>
          </div>
          <span className="text-[10px] text-[var(--text-muted)] shrink-0">{latestEdict.action}</span>
        </div>
      )}

      {/* 4. Five Living Shade Cards */}
      <div className="grid grid-cols-1 lg:grid-cols-2 xl:grid-cols-3 gap-4">
        {orderedShades.map((shade) => {
          const isHighlighted = shadeFilter === shade.id;
          const isExiled = shade.status === "exiled";
          const isExpanded = Boolean(expandedLedgers[shade.id]);
          const topMemory = shade.memories?.[shade.memories.length - 1];
          const strippedEntries = Object.entries(shade.stripped_authorities || {});
          const disp = computeDispositionLabel(shade);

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
                    <span className={`px-1.5 py-0.5 rounded text-[9.5px] font-semibold uppercase ${disp.cls}`}>
                      {disp.label}
                    </span>
                    <span className="px-1.5 py-0.5 rounded text-[9.5px] bg-white/5 text-[var(--text-secondary)]">
                      {shade.mood_state}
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

              {/* Named Rival Affinity Chips with Tooltips */}
              <div className="flex flex-wrap gap-1">
                {Object.entries(shade.bonds || {}).map(([otherId, score]) => {
                  const otherVis = resolveEntityVisual(otherId);
                  const rel =
                    score >= 25
                      ? "Trusted ally"
                      : score >= 10
                      ? "Warm bond"
                      : score <= -25
                      ? "Bitter rival"
                      : score <= -10
                      ? "Friction"
                      : "Neutral peer";
                  const labelText = `${otherVis.shortName} ${score >= 0 ? `+${score}` : score}`;
                  const tip = `Bond with ${otherVis.name} (${otherVis.title}): ${score >= 0 ? `+${score}` : score} — ${rel}`;
                  return (
                    <span
                      key={otherId}
                      title={tip}
                      aria-label={tip}
                      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[10px] border ${
                        score >= 15
                          ? "bg-emerald-500/10 border-emerald-500/25 text-emerald-300"
                          : score <= -15
                          ? "bg-rose-500/10 border-rose-500/25 text-rose-300"
                          : "bg-white/5 border-white/10 text-[var(--text-muted)]"
                      }`}
                    >
                      <EntitySigil entityId={otherId} size={11} />
                      <span>{labelText}</span>
                    </span>
                  );
                })}
              </div>

              {/* Authority Chips (interactive in Admin Overrides mode) */}
              <div className="space-y-1">
                <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                  {adminMode ? "Authorities (click to strip/restore)" : "Authorities"}
                </div>
                <div className="flex flex-wrap gap-1">
                  {shade.authorities.map((auth) => {
                    const holder = shade.stripped_authorities?.[auth];
                    if (holder) {
                      const hName = resolveEntityVisual(holder).shortName;
                      return adminMode ? (
                        <button
                          key={auth}
                          type="button"
                          onClick={() => void runTribunal({ action: "grant", shade_id: shade.id, authority: auth, reason: "Restored by admin override" })}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-500/10 border border-rose-500/35 text-rose-300 line-through text-[10px]"
                          title={`Stripped — held by ${resolveEntityVisual(holder).name}. Click to restore.`}
                        >
                          <ShieldOff className="w-2.5 h-2.5" />
                          {auth}
                          <span className="no-underline text-[9px]">({hName})</span>
                        </button>
                      ) : (
                        <span
                          key={auth}
                          title={`Stripped — currently held by ${resolveEntityVisual(holder).name}`}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-500/10 border border-rose-500/35 text-rose-300 line-through text-[10px]"
                        >
                          <ShieldOff className="w-2.5 h-2.5" />
                          {auth}
                          <span className="no-underline text-[9px]">→ {hName}</span>
                        </span>
                      );
                    }
                    return adminMode ? (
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
                    ) : (
                      <span
                        key={auth}
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px]"
                        style={{
                          borderColor: `${shade.accent}35`,
                          backgroundColor: `${shade.accent}10`,
                          color: "var(--text-primary)",
                        }}
                      >
                        {auth}
                      </span>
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

              {/* Clean Primary Actions */}
              <div className="flex flex-wrap gap-1.5 pt-1 border-t border-white/5 mt-auto">
                <button
                  type="button"
                  onClick={() => void openChamber(shade.id)}
                  className="px-2.5 py-1 rounded-md border text-[10.5px] font-semibold inline-flex items-center gap-1 transition"
                  style={{
                    borderColor: `${shade.accent}55`,
                    backgroundColor: `${shade.accent}18`,
                    color: shade.accent,
                  }}
                >
                  <MessageSquare className="w-3 h-3" />
                  Converse
                </button>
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
                  className="px-2 py-1 rounded-md bg-white/5 hover:bg-white/10 text-[10px]"
                >
                  Meetings
                </button>

                {adminMode && (
                  <>
                    <button
                      type="button"
                      disabled={busyKey === `commend:${shade.id}`}
                      onClick={() => void runTribunal({ action: "commend", shade_id: shade.id, reason: "Exemplary service" })}
                      className="px-2 py-1 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-300 text-[10px] inline-flex items-center gap-1"
                    >
                      <Award className="w-2.5 h-2.5" />
                      Commend
                    </button>
                    <button
                      type="button"
                      disabled={busyKey === `censure:${shade.id}`}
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
                  </>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* 5. Sovereign Decree Theatre */}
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
              const stanceKey = String(st.stance || "").toLowerCase();
              const stanceBadge = stanceKey ? STANCE_STYLES[stanceKey] : undefined;
              return (
                <div
                  key={`${sid}-${i}`}
                  className={`p-3 rounded-xl border ${
                    isTakeover
                      ? "bg-amber-500/10 border-amber-500/40"
                      : "bg-white/[0.03] border-white/10"
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-2 mb-1.5">
                    <EntityMedallion entityId={isTakeover ? "heavenly_principles" : sid} size="sm" />
                    <span className="font-semibold text-[var(--text-primary)]">
                      {String(st.name || sid)}
                    </span>
                    {stanceBadge && (
                      <span className={`px-1.5 py-0.5 rounded border text-[9px] uppercase ${stanceBadge.cls}`}>
                        {stanceBadge.label}
                      </span>
                    )}
                    <span className="text-[10px] text-[var(--text-muted)]">
                      {String(st.mood_state || "")}
                    </span>
                    {Number(st.tool_calls || 0) > 0 && (
                      <span className="ml-auto px-1.5 py-0.5 rounded bg-white/10 text-[9.5px]">
                        {String(st.tool_calls)} tools
                      </span>
                    )}
                  </div>
                  <div className="text-[11px] text-[var(--text-secondary)]">
                    <MarkdownRenderer content={String(st.text || "")} />
                  </div>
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

      {/* 6. Tribunal Edict Audit Trail */}
      <div className="p-4 rounded-2xl border border-white/10 bg-[#0b0c12] space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="font-semibold text-[var(--text-primary)]">Sovereign Edict Audit Trail</div>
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
              Admin Override — Revoke [{stripModal.authority}] from {shades[stripModal.shadeId]?.name}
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
                    reason: m.reason || "Revoked via admin override",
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
