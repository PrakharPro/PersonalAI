import { useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  FileCode2,
  Flame,
  RefreshCw,
  Search,
  Send,
  ShieldAlert,
  ShieldCheck,
  Square,
  Swords,
  Trophy,
} from "lucide-react";
import { isCelestiaPhaseTerminal, useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type { ArenaRunResult } from "../../../types";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  PhaseTelemetryRibbon,
  sanitizeCelestiaDisplayText,
  StatusChip,
  type CelestiaTone,
} from "../CelestiaPrimitives";
import { ResizeHandle } from "../ResizeHandle";
import type { CelestiaModuleSlotProps } from "../types";
import {
  buildArenaBattleLog,
  buildArenaDuelBracket,
  deriveLiveArenaRound,
  filterBattleLogTurns,
  getContenderAdvancementPath,
  type ArenaBattleActorFilter,
  type ArenaBracketKindFilter,
} from "./arenaDuelBracket";

const BRACKET_KIND_OPTIONS: ReadonlyArray<{ id: ArenaBracketKindFilter; label: string }> = [
  { id: "all", label: "All" },
  { id: "architecture", label: "Architecture" },
  { id: "code", label: "Code" },
  { id: "claim", label: "Claim" },
];

const BATTLE_ACTOR_OPTIONS: ReadonlyArray<{ id: ArenaBattleActorFilter; label: string }> = [
  { id: "all", label: "All" },
  { id: "blue", label: "Blue" },
  { id: "red", label: "Red" },
  { id: "probe", label: "Probe" },
  { id: "judge", label: "Judge" },
];

function toneColorVar(tone: CelestiaTone): string {
  switch (tone) {
    case "ok":
      return "var(--cel-state-ok)";
    case "err":
      return "var(--cel-state-err)";
    case "warn":
      return "var(--cel-state-warn)";
    case "cyan":
      return "var(--cel-cyan)";
    case "gold":
      return "var(--cel-gold)";
    case "iris":
      return "var(--cel-iris)";
    default:
      return "var(--cel-text-3)";
  }
}

type ArenaKind = "architecture" | "code" | "claim";

function extractTeamMarkdown(
  primary?: string,
  secondary?: string,
  fallback?: Record<string, unknown> | string,
  emptyLabel = "No analysis recorded."
): string {
  if (primary && primary.trim()) return primary;
  if (secondary && secondary.trim()) return secondary;
  if (typeof fallback === "string" && fallback.trim()) return fallback;
  if (fallback && typeof fallback === "object") {
    const obj = fallback as Record<string, unknown>;
    const pick = obj.summary ?? obj.defense ?? obj.attack ?? obj.text ?? obj.analysis ?? obj.argument;
    if (typeof pick === "string" && pick.trim()) return pick;
    const parts: string[] = [];
    for (const [k, v] of Object.entries(obj)) {
      if (v === null || v === undefined || v === "") continue;
      if (Array.isArray(v)) {
        parts.push(`**${k.replace(/_/g, " ")}**\n${v.map((x) => `- ${String(x)}`).join("\n")}`);
      } else if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
        parts.push(`**${k.replace(/_/g, " ")}:** ${String(v)}`);
      }
    }
    if (parts.length > 0) return parts.join("\n\n");
  }
  return emptyLabel;
}

function verdictTone(verdict: string): CelestiaTone {
  const v = String(verdict || "").toUpperCase();
  if (v === "HARDENED") return "ok";
  if (v === "VULNERABLE") return "err";
  return "warn";
}

function renderInlineCode(text: string) {
  const parts = text.split(/(`[^`]+`)/g);
  return parts.map((part, i) => {
    if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
      return (
        <code
          key={i}
          className="px-1 py-[1px] rounded-[var(--cel-r-chip)] border font-mono text-[11px]"
          style={{
            backgroundColor: "var(--cel-code-surface)",
            borderColor: "var(--cel-hairline)",
            color: "var(--cel-text-1)",
          }}
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    return <span key={i}>{part}</span>;
  });
}

export function ArenaWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const arenaRuns = useWorkbenchStore((s) => s.arenaRuns);
  const activeArena = useWorkbenchStore((s) => s.activeArena);
  const arenaLoading = useWorkbenchStore((s) => s.arenaLoading);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const celestiaEventLog = useWorkbenchStore((s) => s.celestiaEventLog);
  const celestiaPollingActive = useWorkbenchStore((s) => s.celestiaPollingActive);
  const activeThreadId = useWorkbenchStore((s) => s.runtime.active_thread_id);

  const refreshArenaHistory = useWorkbenchStore((s) => s.refreshArenaHistory);
  const startArenaStressTest = useWorkbenchStore((s) => s.startArenaStressTest);
  const setActiveArena = useWorkbenchStore((s) => s.setActiveArena);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const setNav = useWorkbenchStore((s) => s.setNav);

  const openArtifactPreview = useCelestiaLayoutStore((s) => s.openArtifactPreview);

  // Launcher state
  const [target, setTarget] = useState("");
  const [kind, setKind] = useState<ArenaKind>("architecture");
  const [testCode, setTestCode] = useState("");
  const [showProbeEditor, setShowProbeEditor] = useState(false);

  // Display state
  const [splitRatio, setSplitRatio] = useState(50);
  const [showProbeOutput, setShowProbeOutput] = useState(false);
  const [showSummary, setShowSummary] = useState(true);
  const [historyQuery, setHistoryQuery] = useState("");
  const [showBracket, setShowBracket] = useState(true);
  const [bracketKindFilter, setBracketKindFilter] = useState<ArenaBracketKindFilter>("all");
  const [selectedMatchId, setSelectedMatchId] = useState<string | null>(null);
  const [showBattleLog, setShowBattleLog] = useState(true);
  const [battleActorFilter, setBattleActorFilter] = useState<ArenaBattleActorFilter>("all");
  const [selectedTurnIdx, setSelectedTurnIdx] = useState<number | null>(null);

  // Load history on mount
  useEffect(() => {
    void refreshArenaHistory(false);
  }, [refreshArenaHistory]);

  // Auto-select arenaRuns[0] on initial load (test_v9 requirement)
  useEffect(() => {
    if (!activeArena && arenaRuns.length > 0) {
      setActiveArena(arenaRuns[0]);
    }
  }, [activeArena, arenaRuns, setActiveArena]);

  const activeRun = useMemo(() => {
    for (const rid of celestiaRunOrder) {
      const r = celestiaRuns[rid];
      if (r && r.kind === "arena" && !isCelestiaPhaseTerminal(r.phase)) return r;
    }
    for (const rid of celestiaRunOrder) {
      const r = celestiaRuns[rid];
      if (r && r.kind === "arena") return r;
    }
    return null;
  }, [celestiaRuns, celestiaRunOrder]);

  const isRunning = Boolean(activeRun && !isCelestiaPhaseTerminal(activeRun.phase));
  const elapsed = useCelestiaElapsed(activeRun);

  // Derive live Arena stepper phases from partialData, statusDetail, and arena.* events
  const liveArenaState = useMemo(
    () => deriveLiveArenaRound(activeRun, celestiaEventLog),
    [activeRun, celestiaEventLog]
  );
  const arenaSteps = activeRun ? liveArenaState.steps : undefined;

  const currentArena: ArenaRunResult | null = activeArena ?? arenaRuns[0] ?? null;

  // Interactive Duel Bracket & Advancement Forecasting
  const duelBracket = useMemo(
    () =>
      buildArenaDuelBracket({
        arenaRuns,
        activeRun,
        celestiaEventLog,
        kindFilter: bracketKindFilter,
        selectedRunId: currentArena?.run_id ?? (isRunning && activeRun ? activeRun.runId : null),
      }),
    [arenaRuns, activeRun, celestiaEventLog, bracketKindFilter, currentArena?.run_id, isRunning]
  );

  const selectedPath = useMemo(
    () => getContenderAdvancementPath(duelBracket, duelBracket.selectedRunId),
    [duelBracket]
  );

  const inspectedMatch = useMemo(() => {
    if (selectedMatchId) {
      const exact = duelBracket.matches.find((m) => m.id === selectedMatchId);
      if (exact) return exact;
    }
    const onPath = duelBracket.matches.find((m) => m.onSelectedPath && m.roundIndex === 0);
    return onPath || duelBracket.matches[0] || null;
  }, [duelBracket.matches, selectedMatchId]);

  // Turn-by-Turn Battle Log & Momentum Curve
  const battleLog = useMemo(
    () =>
      buildArenaBattleLog({
        arena: currentArena,
        activeRun,
        celestiaEventLog,
      }),
    [currentArena, activeRun, celestiaEventLog]
  );

  const filteredTurns = useMemo(
    () => filterBattleLogTurns(battleLog.turns, battleActorFilter),
    [battleLog.turns, battleActorFilter]
  );

  const activeTurnIndex = useMemo(() => {
    if (filteredTurns.length === 0) return -1;
    if (selectedTurnIdx !== null && selectedTurnIdx >= 0 && selectedTurnIdx < filteredTurns.length) {
      return selectedTurnIdx;
    }
    return filteredTurns.length - 1;
  }, [filteredTurns.length, selectedTurnIdx]);

  const activeTurn = activeTurnIndex >= 0 ? filteredTurns[activeTurnIndex] : null;
  const activeSparkPt = useMemo(() => {
    if (battleLog.sparklinePoints.length === 0) return null;
    const globalIdx = activeTurn ? activeTurn.index : battleLog.sparklinePoints.length - 1;
    return (
      battleLog.sparklinePoints[globalIdx] ||
      battleLog.sparklinePoints[battleLog.sparklinePoints.length - 1]
    );
  }, [battleLog.sparklinePoints, activeTurn]);

  useEffect(() => {
    setSelectedTurnIdx(null);
  }, [battleLog.runId, battleActorFilter]);

  const handlePrefillLauncher = (nextTarget: string, nextKind?: string, mode?: "rematch" | "challenge") => {
    const cleanKind: ArenaKind =
      nextKind === "code" || nextKind === "claim" ? nextKind : "architecture";
    setKind(cleanKind);
    setTarget(mode === "challenge" ? `Challenge vs ${nextTarget}: ` : nextTarget);
  };

  const blueMarkdown = useMemo(() => {
    if (isRunning && activeRun?.partialData) {
      const pd = activeRun.partialData as Record<string, unknown>;
      if (typeof pd.blue_defense === "string" && pd.blue_defense.trim()) {
        return pd.blue_defense;
      }
    }
    if (!currentArena) return "";
    return extractTeamMarkdown(
      currentArena.blue_defense,
      currentArena.blue_summary,
      currentArena.blue_team,
      "Defending invariants and reliability guarantees."
    );
  }, [isRunning, activeRun, currentArena]);

  const redMarkdown = useMemo(() => {
    if (isRunning && activeRun?.partialData) {
      const pd = activeRun.partialData as Record<string, unknown>;
      if (typeof pd.red_attack === "string" && pd.red_attack.trim()) {
        return pd.red_attack;
      }
    }
    if (!currentArena) return "";
    return extractTeamMarkdown(
      currentArena.red_attack,
      currentArena.red_summary,
      currentArena.red_team,
      "Probing edge cases and adversarial failure modes."
    );
  }, [isRunning, activeRun, currentArena]);

  const filteredHistory = useMemo(() => {
    const q = historyQuery.trim().toLowerCase();
    return arenaRuns.filter((r) => {
      if (!q) return true;
      return `${r.target} ${r.kind || ""} ${r.verdict}`.toLowerCase().includes(q);
    });
  }, [arenaRuns, historyQuery]);

  const handleLaunch = async () => {
    const clean = target.trim();
    if (!clean || isRunning) return;
    await startArenaStressTest({
      target: clean,
      kind,
      test_code: testCode.trim() || undefined,
      threadId: activeThreadId || "default",
    });
  };

  const handleInspectReport = () => {
    if (!currentArena) return;
    const isHtml = Boolean(currentArena.html_report);
    openArtifactPreview({
      id: `arena_${currentArena.run_id}`,
      title: `Arena Proof: ${currentArena.target.slice(0, 36)}`,
      kind: isHtml ? "html" : "markdown",
      content:
        currentArena.html_report ||
        currentArena.summary_md ||
        `# ${currentArena.target}\n\nVerdict: **${currentArena.verdict}** (${currentArena.confidence ?? 0}%)`,
      sourceTab: "arena",
    });
  };

  const handleOpenInCanvas = () => {
    if (!currentArena) return;
    const isHtml = Boolean(currentArena.html_report);
    setNav("chat");
    openArtifact(
      {
        id: `arena_${currentArena.run_id}`,
        kind: isHtml ? "html" : "markdown",
        title: `Arena Proof: ${currentArena.target.slice(0, 36)}`,
        language: isHtml ? "html" : "markdown",
        file_path: "",
        content:
          currentArena.html_report ||
          currentArena.summary_md ||
          `# ${currentArena.target}\n\nVerdict: **${currentArena.verdict}** (${currentArena.confidence ?? 0}%)`,
      },
      "preview"
    );
  };

  const handleSendPatch = (patch: string, vuln?: string) => {
    const header = currentArena ? `Apply hardening patch for "${currentArena.target}":` : "Apply hardening patch:";
    const body = vuln
      ? `${header}\n\nVulnerability: ${vuln}\nPatch: ${patch}`
      : `${header}\n\n${patch}`;
    injectComposerPrompt(body);
  };

  const vulns = currentArena?.vulnerabilities || [];
  const patches = currentArena?.hardening_patches || [];
  const pairCount = Math.max(vulns.length, patches.length);
  const confidence = Math.max(0, Math.min(100, Number(currentArena?.confidence ?? 0)));
  const vTone = currentArena ? verdictTone(currentArena.verdict) : "neutral";
  const padCls = density === "compact" ? "p-2.5" : "p-3";

  return (
    <div className={`flex flex-col h-full min-h-0 gap-2.5 overflow-y-auto ${padCls}`}>
      {/* Launcher Card */}
      <div className="cel-panel p-2.5 shrink-0 space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Arena target kind"
            value={kind}
            onChange={(e) => setKind(e.target.value as ArenaKind)}
            className="cel-input px-2.5 py-1.5 font-mono text-[11px] uppercase shrink-0"
          >
            <option value="architecture">Architecture</option>
            <option value="code">Code</option>
            <option value="claim">Claim</option>
          </select>

          <input
            type="text"
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && target.trim() && !isRunning) {
                void handleLaunch();
              }
            }}
            placeholder="Target system, algorithm, code path, or claim to stress-test..."
            aria-label="Arena stress test target"
            className="cel-input flex-1 min-w-[200px] px-3 py-1.5"
          />

          <button
            type="button"
            onClick={() => setShowProbeEditor((v) => !v)}
            className={`cel-btn px-2.5 py-1.5 text-[11px] shrink-0 ${
              showProbeEditor || testCode.trim() ? "cel-btn-gold" : ""
            }`}
          >
            {showProbeEditor ? (
              <ChevronDown className="w-3.5 h-3.5" />
            ) : (
              <ChevronRight className="w-3.5 h-3.5" />
            )}
            Python Probe
          </button>

          {isRunning && activeRun ? (
            <button
              type="button"
              onClick={() => void cancelCelestiaRun(activeRun.runId)}
              className="cel-btn cel-btn-danger px-3 py-1.5 font-semibold shrink-0"
            >
              <Square className="w-3 h-3 fill-current" />
              Cancel
            </button>
          ) : (
            <button
              type="button"
              disabled={!target.trim()}
              onClick={() => void handleLaunch()}
              className="cel-btn cel-btn-cyan px-3.5 py-1.5 font-semibold shrink-0"
            >
              <Swords className="w-3.5 h-3.5" />
              Stress Test
            </button>
          )}
        </div>

        {showProbeEditor && (
          <div className="space-y-1 pt-1">
            <div className="cel-telemetry">Optional Python Proof Probe (sandboxed)</div>
            <textarea
              rows={4}
              value={testCode}
              onChange={(e) => setTestCode(e.target.value)}
              placeholder={"# assert invariants here\nassert True, 'Probe passed'"}
              aria-label="Arena Python probe code"
              className="cel-input w-full px-3 py-2 font-mono text-[11.5px] leading-relaxed resize-y"
            />
          </div>
        )}
      </div>

      {/* Live Telemetry Stepper */}
      {activeRun && (isRunning || activeRun.phase === "errored" || activeRun.phase === "cancelled") && (
        <div className="shrink-0">
          <PhaseTelemetryRibbon
            run={activeRun}
            elapsedMs={elapsed.elapsedMs}
            waitTier={elapsed.waitTier}
            steps={arenaSteps}
            pollingActive={celestiaPollingActive}
            onCancel={(rid) => void cancelCelestiaRun(rid)}
            onRetry={(rid) => void retryCelestiaRun(rid)}
            onCheckStatus={() => void resyncCelestiaJobs()}
            compact={isCompactStage}
          />
        </div>
      )}

      {/* Main Arena Content */}
      {!currentArena && !isRunning ? (
        <div className="cel-panel flex-1 min-h-[240px] flex flex-col items-center justify-center gap-2 p-8 text-center">
          <Swords className="w-7 h-7 opacity-40" style={{ color: "var(--cel-cyan)" }} />
          <div className="text-[13px] font-medium" style={{ color: "var(--cel-text-2)" }}>
            {arenaLoading ? "Loading Arena runs..." : "Red/Blue Adversarial Arena"}
          </div>
          <p className="text-[11.5px] max-w-[360px]" style={{ color: "var(--cel-text-3)" }}>
            Launch a parallel Blue-Team Advocate vs Red-Team Stress-Tester engagement to obtain a calibrated Chief Judge verdict.
          </p>
        </div>
      ) : (
        <div className="flex flex-col gap-2.5">
          {/* Chief Judge Verdict Header */}
          {currentArena && (
            <div
              className="cel-reticle-frame overflow-hidden shrink-0"
              data-tone={vTone === "ok" ? undefined : vTone === "err" ? "err" : "warn"}
            >
              <div className="cel-coord-bar">
                <span>CHIEF JUDGE CALIBRATION · {currentArena.kind || "architecture"}</span>
                <div className="flex items-center gap-2">
                  {currentArena.duration_ms ? (
                    <span>{(currentArena.duration_ms / 1000).toFixed(1)}s</span>
                  ) : null}
                  <span>RUN·{currentArena.run_id.slice(-6).toUpperCase()}</span>
                </div>
              </div>
              <div className="p-3 flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-2.5 min-w-0 flex-1">
                  {vTone === "ok" ? (
                    <ShieldCheck className="w-6 h-6 shrink-0" style={{ color: "var(--cel-state-ok)" }} />
                  ) : (
                    <ShieldAlert
                      className="w-6 h-6 shrink-0"
                      style={{
                        color:
                          vTone === "err" ? "var(--cel-state-err)" : "var(--cel-state-warn)",
                      }}
                    />
                  )}
                  <div className="min-w-0">
                    <div
                      className="text-[14px] font-semibold truncate"
                      style={{ color: "var(--cel-text-1)" }}
                      title={currentArena.target}
                    >
                      {currentArena.target}
                    </div>
                    <div className="flex items-center gap-2 mt-1">
                      <StatusChip label={currentArena.verdict} tone={vTone} dot size="md" />
                      <div className="flex items-center gap-1.5 min-w-[140px]">
                        <div
                          className="h-1.5 w-24 rounded-full overflow-hidden"
                          style={{ backgroundColor: "var(--cel-hairline-strong)" }}
                        >
                          <div
                            className="h-full transition-all"
                            style={{
                              width: `${confidence}%`,
                              backgroundColor:
                                vTone === "ok"
                                  ? "var(--cel-state-ok)"
                                  : vTone === "err"
                                  ? "var(--cel-state-err)"
                                  : "var(--cel-state-warn)",
                            }}
                          />
                        </div>
                        <span
                          className="font-mono text-[11px] tabular-nums font-semibold"
                          style={{ color: "var(--cel-text-2)" }}
                        >
                          {confidence}%
                        </span>
                      </div>
                    </div>
                  </div>
                </div>

                {/* BOTH Required Report Buttons */}
                <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                  <button
                    type="button"
                    onClick={handleInspectReport}
                    className="cel-btn px-2.5 py-1.5 text-[11px]"
                  >
                    <FileCode2 className="w-3.5 h-3.5" />
                    Inspect Proof Report
                  </button>
                  <button
                    type="button"
                    onClick={handleOpenInCanvas}
                    className="cel-btn cel-btn-cyan px-2.5 py-1.5 text-[11px]"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    Open Proof Report in Canvas
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Arena Live Duel Bracket & Advancement Forecasting */}
          {(duelBracket.contenders.length > 0 || duelBracket.kindCounts.all > 0) && (
            <section
              aria-label="Arena Live Duel Bracket"
              className="cel-panel overflow-hidden shrink-0"
            >
              <div className="px-3 py-2 flex flex-wrap items-center justify-between gap-2 border-b" style={{ borderColor: "var(--cel-hairline)" }}>
                <button
                  type="button"
                  onClick={() => setShowBracket((v) => !v)}
                  aria-expanded={showBracket}
                  className="inline-flex items-center gap-1.5 text-left"
                >
                  {showBracket ? (
                    <ChevronDown className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  ) : (
                    <ChevronRight className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  )}
                  <Trophy className="w-3.5 h-3.5" style={{ color: "var(--cel-gold)" }} />
                  <span className="cel-telemetry font-semibold" style={{ color: "var(--cel-text-1)" }}>
                    Duel Bracket ({duelBracket.contenders.length})
                  </span>
                </button>
                <div className="flex flex-wrap items-center gap-1">
                  {BRACKET_KIND_OPTIONS.map((opt) => {
                    const active = bracketKindFilter === opt.id;
                    return (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() => {
                          setBracketKindFilter(opt.id);
                          setSelectedMatchId(null);
                        }}
                        className={`cel-btn px-2 py-0.5 text-[10px] font-mono ${active ? "cel-btn-cyan" : ""}`}
                      >
                        {opt.label} ({duelBracket.kindCounts[opt.id]})
                      </button>
                    );
                  })}
                </div>
              </div>

              {showBracket && (
                <div className="p-3 space-y-2.5">
                  {duelBracket.contenders.length === 0 ? (
                    <div className="text-[11.5px] font-mono py-4 text-center" style={{ color: "var(--cel-text-3)" }}>
                      No Arena contenders match the "{bracketKindFilter}" filter.
                    </div>
                  ) : (
                    <>
                      <div className="overflow-x-auto rounded-[var(--cel-r-control)] border" style={{ borderColor: "var(--cel-hairline)", backgroundColor: "var(--cel-void)" }}>
                        <svg
                          width={duelBracket.svgWidth}
                          height={duelBracket.svgHeight}
                          viewBox={`0 0 ${duelBracket.svgWidth} ${duelBracket.svgHeight}`}
                          aria-label="Arena Tournament Bracket Graph"
                          className="block min-w-full"
                        >
                          {/* Round Column Headers */}
                          {duelBracket.rounds.map((round) => {
                            const firstMatch = round.matches[0];
                            if (!firstMatch) return null;
                            return (
                              <text
                                key={`rh_${round.index}`}
                                x={firstMatch.x + firstMatch.width / 2}
                                y={18}
                                textAnchor="middle"
                                fontSize="10"
                                fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                fill="var(--cel-text-3)"
                              >
                                {round.label.toUpperCase()}
                              </text>
                            );
                          })}

                          {/* Orthogonal Connector Edges */}
                          {duelBracket.edges.map((edge) => (
                            <path
                              key={edge.id}
                              d={edge.pathD}
                              fill="none"
                              stroke={edge.onSelectedPath ? "var(--cel-gold)" : "var(--cel-hairline-strong)"}
                              strokeWidth={edge.onSelectedPath ? 2 : 1.25}
                              strokeDasharray={edge.dashed ? "4 3" : undefined}
                            />
                          ))}

                          {/* Matchup Cards */}
                          {duelBracket.matches.map((match) => {
                            const isInspected = inspectedMatch?.id === match.id;
                            const stroke = isInspected
                              ? "var(--cel-cyan)"
                              : match.onSelectedPath
                              ? "var(--cel-gold)"
                              : "var(--cel-hairline-strong)";
                            const slots = [
                              { data: match.contenderA, prob: match.prediction.winProbA, rowIdx: 0 },
                              { data: match.contenderB, prob: match.prediction.winProbB, rowIdx: 1 },
                            ];
                            return (
                              <g
                                key={match.id}
                                transform={`translate(${match.x}, ${match.y})`}
                                role="button"
                                tabIndex={0}
                                aria-label={`Match ${match.roundLabel} ${match.contenderA?.shortTarget || "BYE"} vs ${match.contenderB?.shortTarget || "BYE"}`}
                                onClick={() => setSelectedMatchId(match.id)}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter" || e.key === " ") {
                                    e.preventDefault();
                                    setSelectedMatchId(match.id);
                                  }
                                }}
                                style={{ cursor: "pointer" }}
                              >
                                <rect
                                  width={match.width}
                                  height={match.height}
                                  rx={6}
                                  fill="var(--cel-surface)"
                                  stroke={stroke}
                                  strokeWidth={isInspected || match.onSelectedPath ? 1.6 : 1}
                                />
                                <line
                                  x1={8}
                                  y1={match.height / 2}
                                  x2={match.width - 8}
                                  y2={match.height / 2}
                                  stroke="var(--cel-hairline)"
                                  strokeWidth={1}
                                />
                                {slots.map(({ data, prob, rowIdx }) => {
                                  const ry = rowIdx * (match.height / 2);
                                  if (!data) {
                                    return (
                                      <text
                                        key={`bye_${rowIdx}`}
                                        x={10}
                                        y={ry + 22}
                                        fontSize="10"
                                        fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                        fill="var(--cel-text-4)"
                                      >
                                        BYE · AUTO-ADVANCE
                                      </text>
                                    );
                                  }
                                  const isWinner = match.winnerId === data.id;
                                  const isSelected = duelBracket.selectedRunId === data.id;
                                  return (
                                    <g
                                      key={`${data.id}_${rowIdx}`}
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        setSelectedMatchId(match.id);
                                        if (data.run) setActiveArena(data.run);
                                      }}
                                    >
                                      <rect
                                        x={2}
                                        y={ry + 2}
                                        width={match.width - 4}
                                        height={match.height / 2 - 4}
                                        rx={4}
                                        fill={isSelected ? "var(--cel-cyan-soft)" : "transparent"}
                                      />
                                      <text
                                        x={9}
                                        y={ry + 16}
                                        fontSize="10"
                                        fontWeight={isWinner ? "700" : "500"}
                                        fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                        fill={data.isLive ? "var(--cel-cyan)" : toneColorVar(data.tone)}
                                      >
                                        #{data.seed}
                                      </text>
                                      <text
                                        x={26}
                                        y={ry + 16}
                                        fontSize="10.5"
                                        fontWeight={isWinner ? "600" : "400"}
                                        fill={isWinner ? "var(--cel-text-1)" : "var(--cel-text-2)"}
                                      >
                                        {data.shortTarget.slice(0, 17)}
                                      </text>
                                      <text
                                        x={match.width - 8}
                                        y={ry + 16}
                                        textAnchor="end"
                                        fontSize="10"
                                        fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                        fill={isWinner ? "var(--cel-gold)" : "var(--cel-text-3)"}
                                      >
                                        {prob}%
                                      </text>
                                      <text
                                        x={26}
                                        y={ry + 30}
                                        fontSize="9.5"
                                        fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                        fill="var(--cel-text-3)"
                                      >
                                        R{data.rating} · {data.isLive ? "LIVE" : data.verdict.slice(0, 4)}
                                      </text>
                                      <text
                                        x={match.width - 8}
                                        y={ry + 30}
                                        textAnchor="end"
                                        fontSize="9.5"
                                        fontFamily="JetBrains Mono Variable, JetBrains Mono, monospace"
                                        fill="var(--cel-text-3)"
                                      >
                                        {data.titleOddsPct.toFixed(1)}% title
                                      </text>
                                      {data.isLive && (
                                        <circle
                                          cx={match.width - 58}
                                          cy={ry + 27}
                                          r={3}
                                          fill="var(--cel-cyan)"
                                          className="cel-beacon-pulse"
                                        />
                                      )}
                                    </g>
                                  );
                                })}
                              </g>
                            );
                          })}
                        </svg>
                      </div>

                      {/* Compact Matchup & Advancement Inspector */}
                      {inspectedMatch && (
                        <div
                          className="rounded-[var(--cel-r-control)] border p-2.5 space-y-2"
                          style={{ borderColor: "var(--cel-hairline)", backgroundColor: "var(--cel-elevated)" }}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-2 min-w-0">
                              <span className="cel-telemetry">{inspectedMatch.roundLabel}</span>
                              <StatusChip
                                label={inspectedMatch.prediction.status.toUpperCase()}
                                tone={inspectedMatch.prediction.status === "live" ? "cyan" : inspectedMatch.prediction.isBye ? "gold" : "ok"}
                                size="sm"
                              />
                              {selectedPath.runId && (
                                <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-gold)" }}>
                                  Path: {selectedPath.roundsReached}R · {selectedPath.titleOddsPct.toFixed(1)}% Title Odds
                                  {selectedPath.projectedChampion ? " · Favored" : ""}
                                </span>
                              )}
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0">
                              {inspectedMatch.contenderA && (
                                <>
                                  <button
                                    type="button"
                                    onClick={() =>
                                      handlePrefillLauncher(
                                        inspectedMatch.contenderA!.target,
                                        inspectedMatch.contenderA!.kind,
                                        "rematch"
                                      )
                                    }
                                    className="cel-btn px-2 py-0.5 text-[10.5px]"
                                  >
                                    <RefreshCw className="w-3 h-3" />
                                    Rematch
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() =>
                                      handlePrefillLauncher(
                                        inspectedMatch.contenderA!.target,
                                        inspectedMatch.contenderA!.kind,
                                        "challenge"
                                      )
                                    }
                                    className="cel-btn cel-btn-gold px-2 py-0.5 text-[10.5px]"
                                  >
                                    <Swords className="w-3 h-3" />
                                    Challenge
                                  </button>
                                </>
                              )}
                            </div>
                          </div>

                          {/* Head-to-Head Win Probability Bar */}
                          <div className="space-y-1">
                            <div className="flex items-center justify-between gap-2 text-[11px] font-mono">
                              <span className="truncate" style={{ color: "var(--cel-cyan)" }}>
                                {inspectedMatch.contenderA
                                  ? `#${inspectedMatch.contenderA.seed} ${inspectedMatch.contenderA.shortTarget} (${inspectedMatch.prediction.winProbA}%)`
                                  : "BYE (0%)"}
                              </span>
                              <span className="truncate" style={{ color: "var(--cel-state-err)" }}>
                                {inspectedMatch.contenderB
                                  ? `(${inspectedMatch.prediction.winProbB}%) ${inspectedMatch.contenderB.shortTarget} #${inspectedMatch.contenderB.seed}`
                                  : "BYE (0%)"}
                              </span>
                            </div>
                            <div
                              className="h-2 w-full rounded-full overflow-hidden flex"
                              style={{ backgroundColor: "var(--cel-hairline-strong)" }}
                            >
                              <div
                                className="h-full transition-all"
                                style={{
                                  width: `${inspectedMatch.prediction.winProbA}%`,
                                  backgroundColor: "var(--cel-cyan)",
                                }}
                              />
                              <div
                                className="h-full transition-all"
                                style={{
                                  width: `${inspectedMatch.prediction.winProbB}%`,
                                  backgroundColor: "var(--cel-state-err)",
                                }}
                              />
                            </div>
                          </div>

                          {/* Decisive Factors */}
                          <div className="flex flex-wrap items-center gap-1.5">
                            {inspectedMatch.prediction.factors.map((f, idx) => (
                              <StatusChip
                                key={`${f.label}_${idx}`}
                                label={`${f.label} (${f.detail})`}
                                tone={f.advantage === "a" ? "cyan" : f.advantage === "b" ? "err" : "neutral"}
                                size="sm"
                              />
                            ))}
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}
            </section>
          )}

          {/* Drag-Resizable Blue-Team Advocate vs Red-Team Stress-Tester */}
          <div className="flex flex-col md:flex-row items-stretch gap-2 md:gap-0 min-h-[200px]">
            <div
              className="cel-panel overflow-hidden flex flex-col min-w-0"
              style={{
                width: isCompactStage ? undefined : `${splitRatio}%`,
                flex: isCompactStage ? "1 1 0%" : undefined,
                borderColor: "var(--cel-cyan-line)",
              }}
            >
              <div
                className="cel-coord-bar shrink-0"
                style={{ color: "var(--cel-cyan)" }}
              >
                <span className="font-semibold">Blue-Team Advocate</span>
                <span>DEFENSE</span>
              </div>
              <div className="p-3.5 flex-1 overflow-y-auto">
                <MarkdownRenderer content={sanitizeCelestiaDisplayText(blueMarkdown)} />
              </div>
            </div>

            {!isCompactStage && (
              <div className="hidden md:flex items-stretch px-1">
                <ResizeHandle
                  orientation="vertical"
                  ariaLabel="Resize Blue and Red team columns"
                  value={splitRatio}
                  min={30}
                  max={70}
                  defaultValue={50}
                  step={4}
                  onResize={setSplitRatio}
                />
              </div>
            )}

            <div
              className="cel-panel overflow-hidden flex flex-col min-w-0 flex-1"
              style={{ borderColor: "var(--cel-state-err-line)" }}
            >
              <div
                className="cel-coord-bar shrink-0"
                style={{ color: "var(--cel-state-err)" }}
              >
                <span className="font-semibold">Red-Team Stress-Tester</span>
                <span>ATTACK</span>
              </div>
              <div className="p-3.5 flex-1 overflow-y-auto">
                <MarkdownRenderer content={sanitizeCelestiaDisplayText(redMarkdown)} />
              </div>
            </div>
          </div>

          {/* Turn-by-Turn Battle Log & Momentum Curve */}
          {battleLog.turns.length > 0 && (
            <section
              aria-label="Arena Turn-by-Turn Battle Log"
              className="cel-panel overflow-hidden shrink-0"
            >
              <div className="px-3 py-2 flex flex-wrap items-center justify-between gap-2 border-b" style={{ borderColor: "var(--cel-hairline)" }}>
                <button
                  type="button"
                  onClick={() => setShowBattleLog((v) => !v)}
                  aria-expanded={showBattleLog}
                  className="inline-flex items-center gap-1.5 text-left"
                >
                  {showBattleLog ? (
                    <ChevronDown className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  ) : (
                    <ChevronRight className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  )}
                  <Flame className="w-3.5 h-3.5" style={{ color: "var(--cel-cyan)" }} />
                  <span className="cel-telemetry font-semibold" style={{ color: "var(--cel-text-1)" }}>
                    Turn-by-Turn Battle Log ({battleLog.turns.length})
                  </span>
                  {battleLog.isLive && (
                    <StatusChip label="LIVE" tone="cyan" dot pulse size="sm" />
                  )}
                </button>

                <div className="flex flex-wrap items-center gap-1">
                  {BATTLE_ACTOR_OPTIONS.map((opt) => (
                    <button
                      key={opt.id}
                      type="button"
                      onClick={() => setBattleActorFilter(opt.id)}
                      className={`cel-btn px-2 py-0.5 text-[10px] font-mono ${
                        battleActorFilter === opt.id ? "cel-btn-cyan" : ""
                      }`}
                    >
                      {opt.label} ({battleLog.actorCounts[opt.id]})
                    </button>
                  ))}
                </div>
              </div>

              {showBattleLog && (
                <div className="p-3 space-y-2.5">
                  {/* Blue vs Red Momentum Tug-of-War & Sparkline */}
                  <div className="grid grid-cols-1 md:grid-cols-[minmax(0,1fr)_auto] gap-3 items-center">
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between text-[10.5px] font-mono">
                        <span style={{ color: "var(--cel-cyan)" }}>
                          BLUE {activeTurn ? activeTurn.momentumAfter : battleLog.finalMomentum}%
                        </span>
                        <span style={{ color: "var(--cel-text-3)" }}>
                          MOMENTUM ·{" "}
                          {battleLog.momentumLeader === "blue"
                            ? "BLUE ADV"
                            : battleLog.momentumLeader === "red"
                            ? "RED ADV"
                            : "EVEN"}
                        </span>
                        <span style={{ color: "var(--cel-state-err)" }}>
                          RED {100 - (activeTurn ? activeTurn.momentumAfter : battleLog.finalMomentum)}%
                        </span>
                      </div>
                      <div
                        className="h-2 w-full rounded-full overflow-hidden flex"
                        style={{ backgroundColor: "var(--cel-hairline-strong)" }}
                      >
                        <div
                          className="h-full transition-all"
                          style={{
                            width: `${activeTurn ? activeTurn.momentumAfter : battleLog.finalMomentum}%`,
                            backgroundColor: "var(--cel-cyan)",
                          }}
                        />
                        <div
                          className="h-full transition-all flex-1"
                          style={{ backgroundColor: "var(--cel-state-err)" }}
                        />
                      </div>

                      {/* Turn Scrubber */}
                      <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                        <button
                          type="button"
                          disabled={activeTurnIndex <= 0}
                          onClick={() => setSelectedTurnIdx(Math.max(0, activeTurnIndex - 1))}
                          className="cel-btn px-2 py-0.5 text-[10.5px]"
                        >
                          <ChevronLeft className="w-3 h-3" /> Prev
                        </button>
                        <span className="font-mono text-[10.5px] tabular-nums px-1" style={{ color: "var(--cel-text-2)" }}>
                          Turn {filteredTurns.length > 0 ? activeTurnIndex + 1 : 0} / {filteredTurns.length}
                        </span>
                        <button
                          type="button"
                          disabled={activeTurnIndex >= filteredTurns.length - 1}
                          onClick={() =>
                            setSelectedTurnIdx(Math.min(filteredTurns.length - 1, activeTurnIndex + 1))
                          }
                          className="cel-btn px-2 py-0.5 text-[10.5px]"
                        >
                          Next <ChevronRight className="w-3 h-3" />
                        </button>
                        <button
                          type="button"
                          disabled={filteredTurns.length === 0 || activeTurnIndex === filteredTurns.length - 1}
                          onClick={() => setSelectedTurnIdx(filteredTurns.length - 1)}
                          className="cel-btn px-2 py-0.5 text-[10.5px]"
                        >
                          Latest
                        </button>
                      </div>
                    </div>

                    <svg
                      width={battleLog.sparklineWidth}
                      height={battleLog.sparklineHeight}
                      viewBox={`0 0 ${battleLog.sparklineWidth} ${battleLog.sparklineHeight}`}
                      aria-label="Arena Momentum Curve"
                      className="rounded-[var(--cel-r-control)] border shrink-0 max-w-full"
                      style={{ borderColor: "var(--cel-hairline)", backgroundColor: "var(--cel-void)" }}
                    >
                      <line
                        x1={8}
                        y1={battleLog.sparklineHeight / 2}
                        x2={battleLog.sparklineWidth - 8}
                        y2={battleLog.sparklineHeight / 2}
                        stroke="var(--cel-hairline-strong)"
                        strokeDasharray="3 3"
                        strokeWidth={1}
                      />
                      {battleLog.sparklinePolyline && (
                        <polyline
                          points={battleLog.sparklinePolyline}
                          fill="none"
                          stroke="var(--cel-cyan)"
                          strokeWidth={1.75}
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        />
                      )}
                      {activeSparkPt && (
                        <>
                          <circle cx={activeSparkPt.x} cy={activeSparkPt.y} r={5} fill="var(--cel-gold)" opacity={0.22} />
                          <circle cx={activeSparkPt.x} cy={activeSparkPt.y} r={2.6} fill="var(--cel-gold)" />
                        </>
                      )}
                    </svg>
                  </div>

                  {/* Filterable Turn Timeline */}
                  <div className="space-y-1.5 max-h-[260px] overflow-y-auto pr-0.5">
                    {filteredTurns.length === 0 ? (
                      <div className="text-[11px] font-mono py-3 text-center" style={{ color: "var(--cel-text-3)" }}>
                        No battle log turns match actor "{battleActorFilter}".
                      </div>
                    ) : (
                      filteredTurns.map((turn, idx) => {
                        const isSelected = idx === activeTurnIndex;
                        const deltaStr =
                          turn.momentumDelta > 0
                            ? `+${turn.momentumDelta}`
                            : turn.momentumDelta < 0
                            ? `${turn.momentumDelta}`
                            : "±0";
                        return (
                          <div
                            key={turn.id}
                            onClick={() => setSelectedTurnIdx(idx)}
                            className={`rounded-[var(--cel-r-control)] border px-2.5 py-2 cursor-pointer transition ${
                              turn.isLive ? "cel-beacon-pulse" : ""
                            }`}
                            style={{
                              borderColor: isSelected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                              backgroundColor: isSelected ? "var(--cel-elevated)" : "var(--cel-surface)",
                            }}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                                <StatusChip
                                  label={turn.actorLabel}
                                  tone={turn.tone}
                                  dot={turn.isLive}
                                  pulse={turn.isLive}
                                  size="sm"
                                />
                                {turn.badge && (
                                  <StatusChip label={turn.badge} tone={turn.tone} size="sm" />
                                )}
                                <span className="text-[11.5px] font-semibold truncate" style={{ color: "var(--cel-text-1)" }}>
                                  {turn.title}
                                </span>
                              </div>
                              <div className="flex items-center gap-2 font-mono text-[10px] shrink-0 tabular-nums">
                                <span
                                  style={{
                                    color:
                                      turn.momentumDelta > 0
                                        ? "var(--cel-state-ok)"
                                        : turn.momentumDelta < 0
                                        ? "var(--cel-state-err)"
                                        : "var(--cel-text-3)",
                                  }}
                                >
                                  Δ{deltaStr} → {turn.momentumAfter}%
                                </span>
                                <span style={{ color: "var(--cel-text-3)" }}>{turn.offsetLabel}</span>
                              </div>
                            </div>
                            <div className="mt-1 flex flex-wrap items-start justify-between gap-2">
                              <p className="text-[11.5px] leading-relaxed min-w-0 flex-1" style={{ color: "var(--cel-text-2)" }}>
                                {renderInlineCode(turn.body)}
                              </p>
                              {turn.kind === "counter_patch" && turn.patchText && (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    handleSendPatch(turn.patchText!, turn.vulnerabilityText);
                                  }}
                                  className="cel-btn cel-btn-gold px-2 py-0.5 text-[10.5px] shrink-0 whitespace-nowrap"
                                >
                                  <Send className="w-3 h-3" />
                                  Send Patch to Chat
                                </button>
                              )}
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>
                </div>
              )}
            </section>
          )}

          {/* Paired Numbered Vulnerabilities -> Hardening Patches */}
          {currentArena && pairCount > 0 && (
            <div className="cel-panel overflow-hidden">
              <div className="cel-coord-bar">
                <span>
                  VULNERABILITIES → HARDENING PATCHES ({vulns.length} / {patches.length})
                </span>
                <span className="inline-flex items-center gap-1" style={{ color: "var(--cel-state-ok)" }}>
                  <CheckCircle2 className="w-3 h-3" /> 1-CLICK REMEDIATION
                </span>
              </div>
              <div className="divide-y" style={{ borderColor: "var(--cel-hairline)" }}>
                {Array.from({ length: pairCount }).map((_, idx) => {
                  const vuln = vulns[idx];
                  const patch = patches[idx];
                  return (
                    <div
                      key={idx}
                      className="p-3 grid grid-cols-1 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] gap-3.5 items-start"
                      style={{ borderColor: "var(--cel-hairline)" }}
                    >
                      <div className="flex items-start gap-2 min-w-0 pr-1">
                        <span
                          className="font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border shrink-0 tabular-nums"
                          style={{
                            color: "var(--cel-state-err)",
                            backgroundColor: "var(--cel-state-err-soft)",
                            borderColor: "var(--cel-state-err-line)",
                          }}
                        >
                          #{String(idx + 1).padStart(2, "0")}
                        </span>
                        <span
                          className="text-[12px] leading-relaxed"
                          style={{ color: "var(--cel-text-1)" }}
                        >
                          {vuln ? renderInlineCode(vuln) : "—"}
                        </span>
                      </div>
                      <div
                        className="text-[12px] leading-relaxed min-w-0 pr-2"
                        style={{ color: "var(--cel-state-ok)" }}
                      >
                        {patch ? renderInlineCode(patch) : "—"}
                      </div>
                      <div className="flex lg:justify-end shrink-0">
                        {patch && (
                          <button
                            type="button"
                            onClick={() => handleSendPatch(patch, vuln)}
                            className="cel-btn cel-btn-gold px-2.5 py-1 text-[11px] whitespace-nowrap"
                          >
                            <Send className="w-3 h-3" />
                            Send Patch to Chat
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* Collapsible Proof Probe Output */}
          {currentArena && (currentArena.probe_output || currentArena.probe_passed !== undefined) && (
            <div className="cel-panel overflow-hidden">
              <button
                type="button"
                onClick={() => setShowProbeOutput((v) => !v)}
                aria-expanded={showProbeOutput}
                className="w-full px-3 py-2 flex items-center justify-between gap-2 hover:bg-[var(--cel-hover)] transition"
              >
                <div className="flex items-center gap-2">
                  {showProbeOutput ? (
                    <ChevronDown className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  ) : (
                    <ChevronRight className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  )}
                  <span className="cel-telemetry">Proof Probe Output</span>
                </div>
                {currentArena.probe_passed !== null && currentArena.probe_passed !== undefined && (
                  <StatusChip
                    label={currentArena.probe_passed ? "PASSED" : "FAILED"}
                    tone={currentArena.probe_passed ? "ok" : "err"}
                    size="sm"
                  />
                )}
              </button>
              {showProbeOutput && (
                <pre
                  className="px-3.5 py-2.5 border-t font-mono text-[11px] leading-relaxed whitespace-pre-wrap overflow-x-auto"
                  style={{
                    borderColor: "var(--cel-hairline)",
                    backgroundColor: "var(--cel-code-surface)",
                    color:
                      currentArena.probe_passed === false
                        ? "var(--cel-state-err)"
                        : "var(--cel-state-ok)",
                  }}
                >
                  {currentArena.probe_output || "No probe stdout captured."}
                </pre>
              )}
            </div>
          )}

          {/* Collapsible Chief Judge Summary Markdown */}
          {currentArena?.summary_md && (
            <div className="cel-panel overflow-hidden">
              <button
                type="button"
                onClick={() => setShowSummary((v) => !v)}
                aria-expanded={showSummary}
                className="w-full px-3 py-2 flex items-center justify-between gap-2 hover:bg-[var(--cel-hover)] transition"
              >
                <div className="flex items-center gap-2">
                  {showSummary ? (
                    <ChevronDown className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  ) : (
                    <ChevronRight className="w-3.5 h-3.5" style={{ color: "var(--cel-text-3)" }} />
                  )}
                  <span className="cel-telemetry">Chief Judge Summary</span>
                </div>
              </button>
              {showSummary && (
                <div
                  className="px-3.5 py-3 border-t max-w-[80ch]"
                  style={{ borderColor: "var(--cel-hairline)" }}
                >
                  <MarkdownRenderer content={sanitizeCelestiaDisplayText(currentArena.summary_md)} />
                </div>
              )}
            </div>
          )}

          {/* Searchable Recent Arena History Strip */}
          {arenaRuns.length > 0 && (
            <div className="cel-panel p-2.5 space-y-2 shrink-0">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="cel-telemetry">Recent Stress Tests ({filteredHistory.length})</span>
                <div className="relative w-52">
                  <Search
                    className="w-3 h-3 absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none"
                    style={{ color: "var(--cel-text-3)" }}
                  />
                  <input
                    type="text"
                    value={historyQuery}
                    onChange={(e) => setHistoryQuery(e.target.value)}
                    placeholder="Filter history..."
                    aria-label="Filter Arena history"
                    className="cel-input w-full pl-7 pr-2 py-1 text-[11px]"
                  />
                </div>
              </div>
              <div className="flex items-center gap-1.5 overflow-x-auto pb-0.5">
                {filteredHistory.map((r) => {
                  const selected = currentArena?.run_id === r.run_id;
                  const rTone = verdictTone(r.verdict);
                  return (
                    <button
                      key={r.run_id}
                      type="button"
                      onClick={() => setActiveArena(r)}
                      className={`cel-btn px-2 py-1 text-[11px] shrink-0 max-w-[240px] ${
                        selected ? "cel-btn-cyan" : ""
                      }`}
                    >
                      <StatusChip label={r.verdict} tone={rTone} size="sm" />
                      <span className="truncate">{r.target}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
