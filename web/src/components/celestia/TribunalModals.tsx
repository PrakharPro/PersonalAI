import { useEffect, useState } from "react";
import { RotateCcw, ShieldAlert, ShieldOff, Square, X } from "lucide-react";
import { useCelestiaElapsed } from "../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../store";
import { EntityMedallion, resolveEntityVisual } from "../EntityVisuals";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { PhaseTelemetryRibbon, StatusChip } from "./CelestiaPrimitives";
import { CELESTIA_SHADE_IDS } from "./types";

const CONCLAVE_ACTIONS = [
  { id: "statement", label: "Speak Statement" },
  { id: "commend", label: "Commend Shade" },
  { id: "censure", label: "Censure Shade" },
  { id: "strip", label: "Strip Authority" },
  { id: "pardon", label: "Pardon Shade" },
  { id: "exile", label: "Exile Shade" },
  { id: "approve_accord", label: "Approve Accord" },
  { id: "veto_accord", label: "Veto Accord" },
  { id: "close", label: "Close Session" },
] as const;

export function TribunalModals() {
  const activeModal = useCelestiaLayoutStore((s) => s.activeModal);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);

  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const activeTrialByShade = useWorkbenchStore((s) => s.activeTrialByShade);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);

  const runTribunalAction = useWorkbenchStore((s) => s.runTribunalAction);
  const startRedemptionTrial = useWorkbenchStore((s) => s.startRedemptionTrial);
  const clearActiveTrial = useWorkbenchStore((s) => s.clearActiveTrial);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const interveneMeeting = useWorkbenchStore((s) => s.interveneMeeting);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Conclave Admin Override local form state
  const [conclaveAction, setConclaveAction] = useState<string>("statement");
  const [conclaveTarget, setConclaveTarget] = useState<string>("");
  const [conclaveAuthority, setConclaveAuthority] = useState<string>("");
  const [conclaveTransferTo, setConclaveTransferTo] = useState<string>("heavenly_principles");
  const [conclaveStatement, setConclaveStatement] = useState<string>("");
  const [conclaveReason, setConclaveReason] = useState<string>("");
  const [conclaveSuccess, setConclaveSuccess] = useState<string | null>(null);

  const shades = shadesStatus?.shades || {};

  // Reset transient error/feedback when modal changes
  useEffect(() => {
    setError(null);
    setBusy(false);
    setConclaveSuccess(null);
    if (activeModal.kind === "conclave_admin") {
      const live = liveConclaves[activeModal.meetingId];
      const cached = meetingsCache.find((m) => m.id === activeModal.meetingId);
      const firstShade = live?.callerId || cached?.caller_id || CELESTIA_SHADE_IDS[0];
      setConclaveTarget(firstShade);
      setConclaveAction("statement");
      setConclaveAuthority("");
      setConclaveStatement("");
      setConclaveReason("");
    }
  }, [activeModal.kind, activeModal.kind === "conclave_admin" ? activeModal.meetingId : "", liveConclaves, meetingsCache]);

  // Escape dismiss
  useEffect(() => {
    if (activeModal.kind === "none") return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setActiveModal({ kind: "none" });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeModal.kind, setActiveModal]);

  // Redemption Trial live run tracking (must call hook unconditionally)
  const trialShadeId = activeModal.kind === "trial" ? activeModal.shadeId : "";
  const activeTrial = trialShadeId ? activeTrialByShade[trialShadeId] : null;
  const trialRun = activeTrial?.runId ? celestiaRuns[activeTrial.runId] : undefined;
  const trialElapsed = useCelestiaElapsed(trialRun);
  const trialRunning = Boolean(
    activeTrial &&
      !["completed", "cancelled", "errored", "timed_out"].includes(activeTrial.phase)
  );

  if (
    activeModal.kind !== "strip" &&
    activeModal.kind !== "trial" &&
    activeModal.kind !== "conclave_admin"
  ) {
    return null;
  }

  const closeModal = () => setActiveModal({ kind: "none" });

  return (
    <div
      className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeModal();
      }}
      role="dialog"
      aria-modal="true"
    >
      {/* 1. Strip & Transfer Authority Modal */}
      {activeModal.kind === "strip" && (
        <div className="cel-glass-overlay w-full max-w-md p-5 space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2.5 min-w-0">
              <EntityMedallion entityId={activeModal.shadeId} size="sm" variant="orbital" />
              <div className="min-w-0">
                <div className="cel-telemetry" style={{ color: "var(--cel-state-err)" }}>
                  Tribunal Override · Strip Authority
                </div>
                <h3 className="text-[14px] font-semibold text-[var(--cel-text-1)] truncate">
                  Revoke [{activeModal.authority}] from{" "}
                  {shades[activeModal.shadeId]?.name || resolveEntityVisual(activeModal.shadeId).name}
                </h3>
              </div>
            </div>
            <button
              type="button"
              onClick={closeModal}
              aria-label="Close strip modal"
              className="cel-btn h-7 w-7 p-0 shrink-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <div className="space-y-1">
            <label className="cel-telemetry block">Transfer Holder</label>
            <select
              value={activeModal.transferTo}
              onChange={(e) =>
                setActiveModal({ ...activeModal, transferTo: e.target.value })
              }
              aria-label="Transfer authority holder"
              className="cel-input w-full h-9 px-2.5"
            >
              <option value="heavenly_principles">Hold at The Heavenly Principles</option>
              {CELESTIA_SHADE_IDS.filter((sid) => sid !== activeModal.shadeId).map((sid) => (
                <option key={sid} value={sid}>
                  Transfer to {shades[sid]?.name || resolveEntityVisual(sid).name} (Rivalry Escalation)
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1">
            <label className="cel-telemetry block">Reason</label>
            <input
              type="text"
              value={activeModal.reason}
              onChange={(e) =>
                setActiveModal({ ...activeModal, reason: e.target.value })
              }
              placeholder="Reason for revocation..."
              aria-label="Reason for revocation"
              className="cel-input w-full h-9 px-2.5"
            />
          </div>

          {error && (
            <div
              className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px]"
              style={{
                backgroundColor: "var(--cel-state-err-soft)",
                borderColor: "var(--cel-state-err-line)",
                color: "var(--cel-state-err)",
              }}
            >
              {error}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button type="button" onClick={closeModal} className="cel-btn h-8 px-3">
              Cancel
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError(null);
                const res = await runTribunalAction({
                  action: "strip",
                  shade_id: activeModal.shadeId,
                  authority: activeModal.authority,
                  transfer_to: activeModal.transferTo,
                  reason: activeModal.reason.trim() || "Revoked via admin override",
                });
                setBusy(false);
                if (res.ok) {
                  closeModal();
                } else {
                  setError(res.error || "Failed to revoke authority.");
                }
              }}
              className="cel-btn cel-btn-danger h-8 px-3 font-semibold"
            >
              <ShieldOff className="w-3.5 h-3.5" />
              {busy ? "Revoking..." : "Revoke Authority"}
            </button>
          </div>
        </div>
      )}

      {/* 2. Job-Tracked Redemption Trial Modal */}
      {activeModal.kind === "trial" && (
        <div className="cel-glass-overlay w-full max-w-lg p-5 space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2.5 min-w-0">
              <EntityMedallion
                entityId={activeModal.shadeId}
                size="sm"
                variant="orbital"
                working={trialRunning}
              />
              <div className="min-w-0">
                <div className="cel-telemetry" style={{ color: "var(--cel-iris)" }}>
                  Tribunal · Redemption Trial
                </div>
                <h3 className="text-[14px] font-semibold text-[var(--cel-text-1)] truncate">
                  {shades[activeModal.shadeId]?.name || resolveEntityVisual(activeModal.shadeId).name}
                </h3>
              </div>
            </div>
            <button
              type="button"
              onClick={closeModal}
              aria-label="Close trial modal"
              className="cel-btn h-7 w-7 p-0 shrink-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <p className="text-[11.5px] leading-relaxed text-[var(--cel-text-2)]">
            Leave blank to run the built-in domain verification probe, or specify a custom
            challenge. Trials remain tracked if you close this modal.
          </p>

          <textarea
            rows={3}
            value={activeModal.customChallenge}
            onChange={(e) =>
              setActiveModal({ ...activeModal, customChallenge: e.target.value })
            }
            placeholder="Optional custom verification challenge..."
            aria-label="Custom redemption trial challenge"
            disabled={trialRunning}
            className="cel-input w-full p-2.5 resize-y"
          />

          {/* Live Job Telemetry Ribbon */}
          {trialRun && (
            <PhaseTelemetryRibbon
              run={trialRun}
              elapsedMs={trialElapsed.elapsedMs}
              waitTier={trialElapsed.waitTier}
              entityId={activeModal.shadeId}
              compact
              onCancel={(rid) => void cancelCelestiaRun(rid)}
              onRetry={(rid) => void retryCelestiaRun(rid)}
            />
          )}

          {/* Persisted Trial Outcome / Error */}
          {activeTrial && !trialRunning && (activeTrial.resultText || activeTrial.error) && (
            <div
              className="p-3 rounded-[var(--cel-r-control)] border space-y-1.5 text-[11.5px]"
              style={{
                backgroundColor: activeTrial.error
                  ? "var(--cel-state-err-soft)"
                  : activeTrial.passed
                  ? "var(--cel-state-ok-soft)"
                  : "var(--cel-state-warn-soft)",
                borderColor: activeTrial.error
                  ? "var(--cel-state-err-line)"
                  : activeTrial.passed
                  ? "var(--cel-state-ok-line)"
                  : "var(--cel-state-warn-line)",
                color: activeTrial.error
                  ? "var(--cel-state-err)"
                  : activeTrial.passed
                  ? "var(--cel-state-ok)"
                  : "var(--cel-state-warn)",
              }}
            >
              <div className="flex items-center justify-between gap-2">
                <StatusChip
                  label={
                    activeTrial.error
                      ? "ERROR"
                      : activeTrial.offlineDeferred
                      ? "DEFERRED"
                      : activeTrial.passed
                      ? "PASSED"
                      : "FAILED"
                  }
                  tone={
                    activeTrial.error
                      ? "err"
                      : activeTrial.passed
                      ? "ok"
                      : "warn"
                  }
                />
                <button
                  type="button"
                  onClick={() => clearActiveTrial(activeModal.shadeId)}
                  className="text-[10.5px] font-mono hover:underline text-[var(--cel-text-3)]"
                >
                  Clear
                </button>
              </div>
              <div className="leading-relaxed">
                {activeTrial.error || activeTrial.resultText}
              </div>
            </div>
          )}

          {error && (
            <div
              className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px]"
              style={{
                backgroundColor: "var(--cel-state-err-soft)",
                borderColor: "var(--cel-state-err-line)",
                color: "var(--cel-state-err)",
              }}
            >
              {error}
            </div>
          )}

          <div className="flex flex-wrap justify-end gap-2 pt-1">
            <button type="button" onClick={closeModal} className="cel-btn h-8 px-3">
              Close
            </button>
            {trialRunning && activeTrial?.runId ? (
              <button
                type="button"
                onClick={() => void cancelCelestiaRun(activeTrial.runId)}
                className="cel-btn cel-btn-danger h-8 px-3 font-semibold"
              >
                <Square className="w-3 h-3 fill-current" />
                Cancel Trial
              </button>
            ) : activeTrial?.error ? (
              <button
                type="button"
                onClick={async () => {
                  setError(null);
                  await startRedemptionTrial(
                    activeModal.shadeId,
                    activeModal.customChallenge.trim() || undefined
                  );
                }}
                className="cel-btn cel-btn-cyan h-8 px-3 font-semibold"
              >
                <RotateCcw className="w-3.5 h-3.5" />
                Retry Trial
              </button>
            ) : (
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  setError(null);
                  try {
                    await startRedemptionTrial(
                      activeModal.shadeId,
                      activeModal.customChallenge.trim() || undefined
                    );
                  } catch (e) {
                    setError(e instanceof Error ? e.message : "Failed to start trial.");
                  } finally {
                    setBusy(false);
                  }
                }}
                className="cel-btn cel-btn-gold h-8 px-3 font-semibold"
              >
                <ShieldAlert className="w-3.5 h-3.5" />
                Run Trial
              </button>
            )}
          </div>
        </div>
      )}

      {/* 3. Admin Conclave Tribunal Override Modal */}
      {activeModal.kind === "conclave_admin" && (
        <div className="cel-glass-overlay w-full max-w-md p-5 space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <div className="cel-telemetry" style={{ color: "var(--cel-gold)" }}>
                Conclave · Sovereign Override
              </div>
              <h3 className="text-[14px] font-semibold text-[var(--cel-text-1)] truncate">
                Intervene in {activeModal.meetingId}
              </h3>
            </div>
            <button
              type="button"
              onClick={closeModal}
              aria-label="Close conclave override modal"
              className="cel-btn h-7 w-7 p-0 shrink-0"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1">
              <label className="cel-telemetry block">Action</label>
              <select
                value={conclaveAction}
                onChange={(e) => setConclaveAction(e.target.value)}
                aria-label="Conclave override action"
                className="cel-input w-full h-9 px-2"
              >
                {CONCLAVE_ACTIONS.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <label className="cel-telemetry block">Target Shade</label>
              <select
                value={conclaveTarget}
                onChange={(e) => setConclaveTarget(e.target.value)}
                aria-label="Conclave override target shade"
                className="cel-input w-full h-9 px-2"
              >
                <option value="">None / Session</option>
                {CELESTIA_SHADE_IDS.map((sid) => (
                  <option key={sid} value={sid}>
                    {shades[sid]?.name || resolveEntityVisual(sid).name}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {conclaveAction === "strip" && (
            <div className="grid grid-cols-2 gap-2">
              <input
                type="text"
                value={conclaveAuthority}
                onChange={(e) => setConclaveAuthority(e.target.value)}
                placeholder="Authority name..."
                aria-label="Authority to strip"
                className="cel-input h-9 px-2.5"
              />
              <select
                value={conclaveTransferTo}
                onChange={(e) => setConclaveTransferTo(e.target.value)}
                aria-label="Transfer target"
                className="cel-input h-9 px-2"
              >
                <option value="heavenly_principles">Sovereign</option>
                {CELESTIA_SHADE_IDS.filter((s) => s !== conclaveTarget).map((sid) => (
                  <option key={sid} value={sid}>
                    {resolveEntityVisual(sid).shortName}
                  </option>
                ))}
              </select>
            </div>
          )}

          <div className="space-y-1">
            <label className="cel-telemetry block">Statement / Edict Text</label>
            <textarea
              rows={2}
              value={conclaveStatement}
              onChange={(e) => setConclaveStatement(e.target.value)}
              placeholder="Sovereign decree or remark to inject into the conclave..."
              aria-label="Conclave statement"
              className="cel-input w-full p-2 resize-y"
            />
          </div>

          <input
            type="text"
            value={conclaveReason}
            onChange={(e) => setConclaveReason(e.target.value)}
            placeholder="Reason (optional)..."
            aria-label="Override reason"
            className="cel-input w-full h-8 px-2.5"
          />

          {conclaveSuccess && (
            <div
              className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px]"
              style={{
                backgroundColor: "var(--cel-state-ok-soft)",
                borderColor: "var(--cel-state-ok-line)",
                color: "var(--cel-state-ok)",
              }}
            >
              {conclaveSuccess}
            </div>
          )}

          {error && (
            <div
              className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px]"
              style={{
                backgroundColor: "var(--cel-state-err-soft)",
                borderColor: "var(--cel-state-err-line)",
                color: "var(--cel-state-err)",
              }}
            >
              {error}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-1">
            <button type="button" onClick={closeModal} className="cel-btn h-8 px-3">
              Close
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError(null);
                setConclaveSuccess(null);
                const res = await interveneMeeting(activeModal.meetingId, {
                  action: conclaveAction,
                  actor: "heavenly_principles",
                  target_shade_id: conclaveTarget || undefined,
                  authority: conclaveAuthority.trim() || undefined,
                  transfer_to: conclaveAction === "strip" ? conclaveTransferTo : undefined,
                  statement: conclaveStatement.trim() || undefined,
                  reason: conclaveReason.trim() || undefined,
                });
                setBusy(false);
                if (res.ok) {
                  setConclaveSuccess(
                    res.liveQueued
                      ? "Intervention queued into live conclave."
                      : "Intervention recorded."
                  );
                } else {
                  setError(res.error || "Intervention failed.");
                }
              }}
              className="cel-btn cel-btn-gold h-8 px-3 font-semibold"
            >
              {busy ? "Applying..." : "Apply Override"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
