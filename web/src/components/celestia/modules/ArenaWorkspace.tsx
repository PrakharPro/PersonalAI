import { useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileCode2,
  Search,
  Send,
  ShieldAlert,
  ShieldCheck,
  Square,
  Swords,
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

  // Derive live Arena stepper phases
  const arenaSteps = useMemo(() => {
    if (!activeRun) return undefined;
    const pd = (activeRun.partialData || {}) as Record<string, unknown>;
    const blueDone = Boolean(pd.blue_done);
    const redDone = Boolean(pd.red_done);
    const bothDone = blueDone && redDone;
    return [
      {
        id: "blue",
        label: "Blue Team",
        status: (blueDone ? "completed" : isRunning ? "running" : "pending") as
          | "completed"
          | "running"
          | "pending",
      },
      {
        id: "red",
        label: "Red Team",
        status: (redDone ? "completed" : isRunning ? "running" : "pending") as
          | "completed"
          | "running"
          | "pending",
      },
      {
        id: "probe",
        label: "Probe",
        status: (bothDone ? "running" : "pending") as "completed" | "running" | "pending",
      },
      {
        id: "judge",
        label: "Chief Judge",
        status: (activeRun.phase === "completed" ? "completed" : "pending") as
          | "completed"
          | "running"
          | "pending",
      },
    ];
  }, [activeRun, isRunning]);

  const currentArena: ArenaRunResult | null = activeArena ?? arenaRuns[0] ?? null;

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
