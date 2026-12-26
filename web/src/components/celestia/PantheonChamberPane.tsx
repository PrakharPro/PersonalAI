import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Columns2,
  ExternalLink,
  Loader2,
  RotateCcw,
  Send,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { useCelestiaElapsed } from "../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../store";
import { EntityMedallion, resolveEntityVisual } from "../EntityVisuals";
import { MarkdownRenderer } from "../MarkdownRenderer";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import {
  PhaseTelemetryRibbon,
  sanitizeCelestiaDisplayText,
  StatusChip,
  StreamingSurface,
  type CelestiaTone,
} from "./CelestiaPrimitives";
import { CELESTIA_PANTHEON_IDS, type PantheonChamberPaneProps } from "./types";

const STANCE_TONES: Record<string, { label: string; tone: CelestiaTone }> = {
  accept: { label: "Accepted", tone: "ok" },
  obey: { label: "Obeyed", tone: "cyan" },
  negotiate: { label: "Negotiating", tone: "warn" },
  reluctant: { label: "Reluctant", tone: "warn" },
  refuse: { label: "Refused", tone: "err" },
  rebel: { label: "Rebelled", tone: "err" },
  appeal: { label: "Appealing", tone: "iris" },
  sovereign: { label: "Sovereign", tone: "gold" },
};

export function PantheonChamberPane({
  entityId,
  surface,
  onRequestExpandSplit,
  onRequestClose,
}: PantheonChamberPaneProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const chamberSessions = useWorkbenchStore((s) => s.chamberSessions);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const loadChamberHistory = useWorkbenchStore((s) => s.loadChamberHistory);
  const setChamberDraft = useWorkbenchStore((s) => s.setChamberDraft);
  const sendChamberMessage = useWorkbenchStore((s) => s.sendChamberMessage);
  const clearChamberHistory = useWorkbenchStore((s) => s.clearChamberHistory);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);

  const session = chamberSessions[entityId];
  const shades = shadesStatus?.shades || {};
  const shadeInfo = shades[entityId];
  const meta = resolveEntityVisual(entityId);
  const isSovereign = entityId === "heavenly_principles";

  const activeRun = session?.activeRunId ? celestiaRuns[session.activeRunId] : undefined;
  const elapsed = useCelestiaElapsed(activeRun);
  const isStreaming = Boolean(activeRun && elapsed.isActive);
  const isWaitingFirstToken = isStreaming && !activeRun?.streamText?.trim();

  // Keep track of the most recent failed/cancelled run for Retry + Draft recovery
  const lastEntityRun = useMemo(() => {
    const candidates = Object.values(celestiaRuns).filter(
      (r) => r.kind === "chamber" && r.entityId === entityId
    );
    if (candidates.length === 0) return undefined;
    candidates.sort((a, b) => b.startedAtMs - a.startedAtMs);
    return candidates[0];
  }, [celestiaRuns, entityId]);

  const failedRun =
    lastEntityRun &&
    (lastEntityRun.phase === "errored" ||
      lastEntityRun.phase === "timed_out" ||
      lastEntityRun.phase === "cancelled")
      ? lastEntityRun
      : undefined;

  const draft = session?.draft ?? "";
  const messages = session?.messages ?? [];

  // Preserve failed message text back into draft if the user hasn't typed something new
  const restoredRunIdsRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (
      failedRun &&
      (failedRun.phase === "errored" || failedRun.phase === "timed_out") &&
      !restoredRunIdsRef.current.has(failedRun.runId)
    ) {
      const prevTask = String(failedRun.requestPayload?.task || "").trim();
      if (prevTask && !draft.trim()) {
        restoredRunIdsRef.current.add(failedRun.runId);
        setChamberDraft(entityId, prevTask);
      }
    }
  }, [failedRun, draft, entityId, setChamberDraft]);

  // Ensure history is hydrated whenever entityId changes
  useEffect(() => {
    void loadChamberHistory(entityId, false);
  }, [entityId, loadChamberHistory]);

  // Auto-stick scroll to bottom + "Jump to live" affordance
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const stickBottomRef = useRef(true);
  const [showJumpToLive, setShowJumpToLive] = useState(false);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    const atBottom = dist < 72;
    stickBottomRef.current = atBottom;
    setShowJumpToLive(!atBottom);
  };

  const scrollToBottom = (behavior: ScrollBehavior = "smooth") => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior });
    stickBottomRef.current = true;
    setShowJumpToLive(false);
  };

  useEffect(() => {
    if (stickBottomRef.current) {
      scrollToBottom("auto");
    }
  }, [messages.length, activeRun?.streamText, activeRun?.streamThinking, entityId]);

  useEffect(() => {
    stickBottomRef.current = true;
    setShowJumpToLive(false);
  }, [entityId]);

  const handleSwitchEntity = (nextId: string) => {
    if (!nextId || nextId === entityId) return;
    openChamberSession(nextId);
    if (surface === "split") {
      pinSplit({ kind: "chamber", targetId: nextId });
    }
  };

  const handleSend = async () => {
    const clean = draft.trim();
    if (!clean || isStreaming) return;
    stickBottomRef.current = true;
    await sendChamberMessage(entityId, clean, {
      allowExiledDialogue: true,
      sovereignAuthorized: false,
    });
  };

  const handleRetryFailed = () => {
    if (failedRun) {
      stickBottomRef.current = true;
      void retryCelestiaRun(failedRun.runId);
    }
  };

  const handleClear = async () => {
    if (isStreaming) return;
    await clearChamberHistory(entityId);
  };

  const mainChatAlias = isSovereign
    ? "@heavenly_principles "
    : shadeInfo?.alias
    ? `@${shadeInfo.alias} `
    : `@${entityId} `;

  return (
    <section
      aria-label="Pantheon Conversation Chamber"
      className="flex flex-col h-full min-h-0 overflow-hidden"
      style={{ backgroundColor: "var(--cel-surface)" }}
    >
      {/* Chamber Header */}
      <header
        className="px-3 py-2.5 flex items-center justify-between gap-2 shrink-0"
        style={{
          backgroundColor: "var(--cel-deck)",
          borderBottom: "1px solid var(--cel-hairline)",
        }}
      >
        <div className="flex items-center gap-2.5 min-w-0 flex-1">
          <EntityMedallion
            entityId={entityId}
            size="sm"
            variant="orbital"
            status={shadeInfo?.status}
            mood={isSovereign ? "sovereign_pride" : shadeInfo?.mood_state}
            working={isStreaming}
          />
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 min-w-0">
              <select
                aria-label="Select Pantheon entity"
                value={entityId}
                onChange={(e) => handleSwitchEntity(e.target.value)}
                className="cel-input h-7 px-2 text-[12px] font-semibold min-w-0 max-w-[190px] truncate"
                style={{ color: meta.accentVar }}
              >
                {CELESTIA_PANTHEON_IDS.map((pid) => {
                  const pMeta = resolveEntityVisual(pid);
                  const pShade = shades[pid];
                  const exiledTag = pShade?.status === "exiled" ? " (Exiled)" : "";
                  return (
                    <option key={pid} value={pid} style={{ color: "var(--cel-text-1)" }}>
                      {pMeta.name}
                      {exiledTag}
                    </option>
                  );
                })}
              </select>
              {shadeInfo?.status && shadeInfo.status !== "active" && (
                <StatusChip
                  label={shadeInfo.status}
                  tone={shadeInfo.status === "exiled" ? "neutral" : "warn"}
                />
              )}
            </div>
            <div className="text-[10.5px] text-[var(--cel-text-3)] truncate mt-0.5">
              {isSovereign
                ? "Private Sovereign Chamber"
                : entityId === "athena"
                ? "Private Chancellery Chamber · Prime Minister"
                : `${meta.title}${shadeInfo?.mood_state ? ` · ${shadeInfo.mood_state}` : ""}`}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <button
            type="button"
            onClick={() => injectComposerPrompt(mainChatAlias)}
            title={`Open in Main Chat (${mainChatAlias.trim()})`}
            aria-label={`Open in Main Chat (${mainChatAlias.trim()})`}
            className="cel-btn h-7 px-2 text-[11px]"
          >
            <ExternalLink className="w-3 h-3" />
            {surface === "split" && <span>Main Chat</span>}
          </button>

          {surface === "inspector" && onRequestExpandSplit && (
            <button
              type="button"
              onClick={onRequestExpandSplit}
              title="Expand Chamber to Split-Stage"
              aria-label="Expand Chamber to Split-Stage"
              className="cel-btn h-7 w-7 p-0"
            >
              <Columns2 className="w-3.5 h-3.5" />
            </button>
          )}

          <button
            type="button"
            onClick={() => void handleClear()}
            disabled={isStreaming || messages.length === 0}
            title="Clear chamber conversation"
            aria-label="Clear chamber conversation"
            className="cel-btn h-7 w-7 p-0"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </button>

          {onRequestClose && (
            <button
              type="button"
              onClick={onRequestClose}
              title="Close conversation chamber"
              aria-label="Close conversation chamber"
              className="cel-btn h-7 w-7 p-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </header>

      {/* Live Telemetry Ribbon (only when a run is active or just errored) */}
      {activeRun && (
        <div className="px-3 pt-2.5 shrink-0">
          <PhaseTelemetryRibbon
            run={activeRun}
            elapsedMs={elapsed.elapsedMs}
            waitTier={elapsed.waitTier}
            entityId={entityId}
            compact={surface === "inspector"}
            onCancel={(rid) => void cancelCelestiaRun(rid)}
            onRetry={(rid) => void retryCelestiaRun(rid)}
          />
        </div>
      )}

      {/* Full-Height Scrollable Transcript */}
      <div className="relative flex-1 min-h-0 flex flex-col">
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="flex-1 min-h-0 overflow-y-auto px-3 py-3 space-y-2.5"
        >
          {session?.loading && messages.length === 0 ? (
            <div className="py-10 flex flex-col items-center justify-center gap-2 text-[11.5px] text-[var(--cel-text-3)]">
              <Loader2 className="w-4 h-4 animate-spin" style={{ color: "var(--cel-cyan)" }} />
              <span>Loading chamber ledger...</span>
            </div>
          ) : messages.length === 0 && !isStreaming ? (
            <div className="py-10 px-4 text-center space-y-2">
              <div className="inline-flex">
                <EntityMedallion
                  entityId={entityId}
                  size="md"
                  variant="orbital"
                  status={shadeInfo?.status}
                  mood={isSovereign ? "sovereign_pride" : shadeInfo?.mood_state}
                />
              </div>
              <div className="text-[12.5px] font-medium" style={{ color: "var(--cel-text-1)" }}>
                {meta.name}
              </div>
              <p className="text-[11.5px] leading-relaxed max-w-[32ch] mx-auto text-[var(--cel-text-3)]">
                {isSovereign
                  ? "Speak directly as yourself to The Heavenly Principles — distinct from Kiri."
                  : shadeInfo?.status === "exiled"
                  ? `${meta.name} currently speaks from exile. Dialogue remains open for counsel or petition.`
                  : `Direct channel to ${meta.name}. An autonomous Shade may accept, negotiate, refuse, or appeal.`}
              </p>
            </div>
          ) : (
            messages.map((m) => {
              const isUser = m.role === "user";
              const st = m.stance ? STANCE_TONES[m.stance.toLowerCase()] : undefined;
              return (
                <article
                  key={m.id}
                  className={`rounded-[var(--cel-r-control)] border px-3 py-2.5 ${
                    isUser ? "ml-6" : "mr-2 border-l-2"
                  }`}
                  style={{
                    backgroundColor: isUser ? "var(--cel-elevated)" : "var(--cel-void)",
                    borderColor: "var(--cel-hairline)",
                    borderLeftColor: isUser ? "var(--cel-hairline)" : meta.accentVar,
                  }}
                >
                  <div className="flex flex-wrap items-center gap-1.5 mb-1.5">
                    <span
                      className="text-[11px] font-semibold"
                      style={{ color: isUser ? "var(--cel-text-2)" : meta.accentVar }}
                    >
                      {isUser ? "You" : meta.name}
                    </span>
                    {!isUser && st && <StatusChip label={st.label} tone={st.tone} size="sm" />}
                    {!isUser && m.mood_state && (
                      <span className="text-[10px] font-mono text-[var(--cel-text-3)]">
                        {m.mood_state}
                      </span>
                    )}
                    {!isUser && m.model && (
                      <span className="ml-auto text-[10px] font-mono text-[var(--cel-text-4)] truncate max-w-[140px]">
                        {m.model}
                      </span>
                    )}
                  </div>
                  {isUser ? (
                    <div className="text-[12.5px] leading-relaxed whitespace-pre-wrap text-[var(--cel-text-1)] select-text">
                      {m.content}
                    </div>
                  ) : (
                    <div className="select-text">
                      <MarkdownRenderer content={sanitizeCelestiaDisplayText(m.content)} />
                    </div>
                  )}
                </article>
              );
            })
          )}

          {/* Live Streaming Response Surface */}
          {isStreaming && activeRun && (
            <div className="mr-2">
              <StreamingSurface
                entityId={entityId}
                run={activeRun}
                elapsedMs={elapsed.elapsedMs}
                waitTier={elapsed.waitTier}
                text={activeRun.streamText}
                thinking={activeRun.streamThinking}
                traces={activeRun.liveTraces}
                isStreaming={isStreaming}
                isWaitingFirstToken={isWaitingFirstToken}
                reticle={surface === "split"}
                coordLabel={`CHAMBER · ${meta.shortName.toUpperCase()}`}
                headerMeta={
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] font-semibold" style={{ color: meta.accentVar }}>
                      {meta.name}
                    </span>
                    <StatusChip label="LIVE" tone="cyan" dot pulse size="sm" />
                  </div>
                }
                onCancel={() => void cancelCelestiaRun(activeRun.runId)}
                onRetry={() => void retryCelestiaRun(activeRun.runId)}
              />
            </div>
          )}

          {/* Inline Error + Retry Recovery */}
          {(session?.error || (failedRun && !isStreaming)) && (
            <div
              className="rounded-[var(--cel-r-control)] border px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]"
              style={{
                backgroundColor:
                  failedRun?.phase === "cancelled"
                    ? "var(--cel-state-idle-soft)"
                    : "var(--cel-state-err-soft)",
                borderColor:
                  failedRun?.phase === "cancelled"
                    ? "var(--cel-state-idle-line)"
                    : "var(--cel-state-err-line)",
                color:
                  failedRun?.phase === "cancelled"
                    ? "var(--cel-text-2)"
                    : "var(--cel-state-err)",
              }}
            >
              <span className="min-w-0 truncate">
                {session?.error ||
                  failedRun?.error ||
                  (failedRun?.phase === "cancelled" ? "Invocation cancelled." : "Invocation failed.")}
              </span>
              {failedRun && (
                <button
                  type="button"
                  onClick={handleRetryFailed}
                  className="cel-btn px-2 py-1 text-[11px] shrink-0"
                >
                  <RotateCcw className="w-3 h-3" />
                  Retry
                </button>
              )}
            </div>
          )}
        </div>

        {/* Floating Jump to Live pill when scrolled up */}
        {showJumpToLive && (
          <button
            type="button"
            onClick={() => scrollToBottom("smooth")}
            className="cel-btn cel-btn-cyan absolute bottom-3 left-1/2 -translate-x-1/2 px-2.5 py-1 text-[11px] shadow-md"
          >
            <ArrowDown className="w-3 h-3" />
            <span>{isStreaming ? "Jump to live" : "Latest"}</span>
          </button>
        )}
      </div>

      {/* Composer Footer */}
      <footer
        className="p-2.5 shrink-0 flex items-center gap-2"
        style={{
          backgroundColor: "var(--cel-deck)",
          borderTop: "1px solid var(--cel-hairline)",
        }}
      >
        <input
          type="text"
          value={draft}
          onChange={(e) => setChamberDraft(entityId, e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void handleSend();
            }
          }}
          placeholder={`Speak to ${meta.name}...`}
          aria-label={`Message ${meta.name}`}
          className="cel-input flex-1 h-9 px-3 min-w-0"
        />
        {isStreaming && activeRun ? (
          <button
            type="button"
            onClick={() => void cancelCelestiaRun(activeRun.runId)}
            aria-label={`Stop ${meta.name}`}
            className="cel-btn cel-btn-danger h-9 px-3 shrink-0"
          >
            <Square className="w-3 h-3 fill-current" />
            <span>Stop</span>
          </button>
        ) : (
          <button
            type="button"
            disabled={!draft.trim()}
            onClick={() => void handleSend()}
            className="cel-btn cel-btn-gold h-9 px-3 shrink-0 font-semibold"
          >
            <Send className="w-3.5 h-3.5" />
            <span>Send</span>
          </button>
        )}
      </footer>
    </section>
  );
}
