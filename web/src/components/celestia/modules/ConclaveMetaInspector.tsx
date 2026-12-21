import { useState } from "react";
import {
  ArrowRight,
  Copy,
  Download,
  MessageSquare,
  Scale,
  ShieldCheck,
} from "lucide-react";
import { api } from "../../../api";
import { useWorkbenchStore } from "../../../store";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import { StatusChip } from "../CelestiaPrimitives";
import type { ConclaveMetaInspectorProps } from "../types";

export function ConclaveMetaInspector({ meetingId }: ConclaveMetaInspectorProps) {
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const liveConclaves = useWorkbenchStore((s) => s.liveConclaves);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);

  const [exportStatus, setExportStatus] = useState<string | null>(null);
  const [busyExport, setBusyExport] = useState(false);

  const live = meetingId ? liveConclaves?.[meetingId] : undefined;
  const record = meetingId ? meetingsCache.find((m) => m.id === meetingId) : undefined;

  if (!meetingId || (!live && !record)) {
    return (
      <div
        className="p-6 text-center space-y-2"
        style={{ color: "var(--cel-text-3)" }}
      >
        <MessageSquare className="w-6 h-6 mx-auto opacity-45" />
        <div className="text-[12px] font-medium" style={{ color: "var(--cel-text-2)" }}>
          No Conclave Selected
        </div>
        <p className="text-[11px] leading-relaxed">
          Select a live or archived session to inspect RSVPs, bond deltas, psyche shifts, and token usage.
        </p>
      </div>
    );
  }

  const rsvps = Object.entries(
    (live && Object.keys(live.rsvps || {}).length > 0 ? live.rsvps : record?.rsvps) || {}
  );
  const bondDeltas = record?.bond_deltas || [];
  const psycheDeltas = Object.entries(record?.psyche_deltas || {});
  const tokenUsage = record?.token_usage;
  const accord = live?.accord ?? record?.accord;
  const isLive = Boolean(live && (live.status === "inviting" || live.status === "streaming"));
  const modeLabel =
    (live?.mode || record?.mode) === "sovereign_audience"
      ? "Audience"
      : (live?.mode || record?.mode) === "supervised_conclave"
      ? "Supervised"
      : (live?.mode || record?.mode) === "council_of_shades"
      ? "Council"
      : "Private";

  const handleExportDownload = async () => {
    setBusyExport(true);
    setExportStatus(null);
    try {
      const res = await api.exportShadeMeeting(meetingId);
      const blob = new Blob([res.markdown], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = res.filename || `${meetingId}.md`;
      a.click();
      URL.revokeObjectURL(url);
      setExportStatus("Downloaded Markdown transcript.");
    } catch {
      setExportStatus("Export failed.");
    } finally {
      setBusyExport(false);
    }
  };

  const handleCopyMarkdown = async () => {
    setBusyExport(true);
    setExportStatus(null);
    try {
      const res = await api.exportShadeMeeting(meetingId);
      await navigator.clipboard.writeText(res.markdown);
      setExportStatus("Copied Markdown to clipboard.");
    } catch {
      setExportStatus("Clipboard copy failed.");
    } finally {
      setBusyExport(false);
    }
  };

  return (
    <div className="p-3.5 space-y-4">
      {/* Header Summary */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <StatusChip
            label={isLive ? "LIVE STREAM" : modeLabel}
            tone={isLive ? "cyan" : "gold"}
            dot
            pulse={isLive}
            size="sm"
          />
          <span
            className="font-mono text-[10px] tabular-nums"
            style={{ color: "var(--cel-text-3)" }}
          >
            {meetingId.slice(0, 12)}
          </span>
        </div>
        <div
          className="text-[12.5px] font-semibold leading-snug"
          style={{ color: "var(--cel-text-1)" }}
        >
          {live?.topic || record?.topic}
        </div>
        {record?.duration_ms ? (
          <div
            className="font-mono text-[10.5px] tabular-nums"
            style={{ color: "var(--cel-text-3)" }}
          >
            Duration {(record.duration_ms / 1000).toFixed(1)}s · Rev {record.revision}
          </div>
        ) : null}
      </div>

      {/* Quick Actions */}
      <div className="grid grid-cols-2 gap-1.5">
        <button
          type="button"
          disabled={busyExport}
          onClick={() => void handleExportDownload()}
          className="cel-btn px-2 py-1.5 text-[11px]"
        >
          <Download className="w-3.5 h-3.5" />
          Export Markdown
        </button>
        <button
          type="button"
          disabled={busyExport}
          onClick={() => void handleCopyMarkdown()}
          className="cel-btn px-2 py-1.5 text-[11px]"
        >
          <Copy className="w-3.5 h-3.5" />
          Copy MD
        </button>
        <button
          type="button"
          onClick={() =>
            setActiveModal({ kind: "conclave_admin", meetingId })
          }
          className="cel-btn cel-btn-danger col-span-2 px-2.5 py-1.5 text-[11px] font-medium"
        >
          <Scale className="w-3.5 h-3.5" />
          Admin Tribunal Override
        </button>
      </div>
      {exportStatus && (
        <div
          className="font-mono text-[10.5px]"
          style={{ color: "var(--cel-cyan)" }}
        >
          {exportStatus}
        </div>
      )}

      {/* Accord Status */}
      {accord && (
        <div
          className="p-2.5 rounded-[var(--cel-r-control)] border space-y-1.5"
          style={{
            backgroundColor: "var(--cel-deck)",
            borderColor:
              accord.approval_status === "vetoed"
                ? "var(--cel-state-err-line)"
                : accord.approved
                ? "var(--cel-state-ok-line)"
                : "var(--cel-gold-line)",
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="cel-telemetry inline-flex items-center gap-1">
              <ShieldCheck className="w-3 h-3" /> Accord
            </span>
            <StatusChip
              label={
                accord.approval_status === "vetoed"
                  ? "Vetoed"
                  : accord.approved
                  ? "Approved"
                  : "Pending"
              }
              tone={
                accord.approval_status === "vetoed"
                  ? "err"
                  : accord.approved
                  ? "ok"
                  : "warn"
              }
              size="sm"
            />
          </div>
          <p className="text-[11px] leading-snug" style={{ color: "var(--cel-text-2)" }}>
            {accord.summary}
          </p>
        </div>
      )}

      {/* RSVPs */}
      <div className="space-y-2">
        <div className="cel-telemetry">Participant RSVPs ({rsvps.length})</div>
        {rsvps.length === 0 ? (
          <div className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
            No RSVPs recorded.
          </div>
        ) : (
          <div className="space-y-1.5">
            {rsvps.map(([sid, r]) => (
              <div
                key={sid}
                className="p-2 rounded-[var(--cel-r-control)] border space-y-1"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <EntityMedallion entityId={sid} size="xs" variant="orbital" />
                    <span
                      className="text-[11.5px] font-medium truncate"
                      style={{ color: "var(--cel-text-1)" }}
                    >
                      {resolveEntityVisual(sid).shortName}
                    </span>
                  </div>
                  <StatusChip
                    label={r.decision}
                    tone={
                      r.decision === "rejected" || r.decision === "blocked_exile"
                        ? "err"
                        : r.decision === "mandatory"
                        ? "gold"
                        : "ok"
                    }
                    size="sm"
                  />
                </div>
                {r.reply && (
                  <p className="text-[10.5px] leading-snug" style={{ color: "var(--cel-text-2)" }}>
                    &ldquo;{r.reply}&rdquo;
                  </p>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Bond Deltas */}
      <div className="space-y-2">
        <div className="cel-telemetry">Bond Shifts ({bondDeltas.length})</div>
        {bondDeltas.length === 0 ? (
          <div className="text-[11px]" style={{ color: "var(--cel-text-3)" }}>
            No relationship bond changes recorded.
          </div>
        ) : (
          <div className="space-y-1">
            {bondDeltas.map((b, idx) => (
              <div
                key={idx}
                className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border flex items-center justify-between gap-2"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                }}
              >
                <div className="min-w-0">
                  <div
                    className="flex items-center gap-1 text-[11px] font-medium"
                    style={{ color: "var(--cel-text-1)" }}
                  >
                    <EntitySigil entityId={b.from_id} size={11} />
                    <span>{resolveEntityVisual(b.from_id).shortName}</span>
                    <ArrowRight className="w-2.5 h-2.5" style={{ color: "var(--cel-text-3)" }} />
                    <EntitySigil entityId={b.to_id} size={11} />
                    <span>{resolveEntityVisual(b.to_id).shortName}</span>
                  </div>
                  {b.reason && (
                    <div
                      className="text-[10px] truncate"
                      style={{ color: "var(--cel-text-3)" }}
                    >
                      {b.reason}
                    </div>
                  )}
                </div>
                <span
                  className="font-mono text-[11px] tabular-nums font-semibold shrink-0"
                  style={{
                    color:
                      b.delta > 0
                        ? "var(--cel-state-ok)"
                        : b.delta < 0
                        ? "var(--cel-state-err)"
                        : "var(--cel-text-3)",
                  }}
                >
                  {b.delta > 0 ? `+${b.delta}` : b.delta}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Psyche Deltas */}
      {psycheDeltas.length > 0 && (
        <div className="space-y-2">
          <div className="cel-telemetry">Psyche Shifts</div>
          <div className="space-y-1.5">
            {psycheDeltas.map(([sid, metrics]) => (
              <div
                key={sid}
                className="p-2 rounded-[var(--cel-r-control)] border space-y-1"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                }}
              >
                <div className="flex items-center gap-1.5 text-[11px] font-medium">
                  <EntitySigil entityId={sid} size={11} />
                  <span style={{ color: "var(--cel-text-1)" }}>
                    {resolveEntityVisual(sid).shortName}
                  </span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(metrics || {}).map(([k, v]) => (
                    <span
                      key={k}
                      className="font-mono text-[10px] tabular-nums px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border"
                      style={{
                        backgroundColor: "var(--cel-void)",
                        borderColor: "var(--cel-hairline)",
                        color:
                          v > 0
                            ? "var(--cel-state-ok)"
                            : v < 0
                            ? "var(--cel-state-err)"
                            : "var(--cel-text-3)",
                      }}
                    >
                      {k} {v > 0 ? `+${v}` : v}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Token Telemetry */}
      {tokenUsage && (
        <div
          className="p-2.5 rounded-[var(--cel-r-control)] border space-y-1.5"
          style={{
            backgroundColor: "var(--cel-deck)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="cel-telemetry">Token Usage</div>
          <div className="grid grid-cols-2 gap-2 font-mono text-[11px] tabular-nums">
            <div>
              <div className="text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                TOTAL TOKENS
              </div>
              <div style={{ color: "var(--cel-text-1)" }}>
                {(tokenUsage.total_tokens ?? 0).toLocaleString()}
              </div>
            </div>
            <div>
              <div className="text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                EST. COST
              </div>
              <div style={{ color: "var(--cel-gold)" }}>
                ${Number(tokenUsage.est_usd ?? 0).toFixed(4)}
              </div>
            </div>
            {tokenUsage.tier && (
              <div className="col-span-2 text-[10.5px]" style={{ color: "var(--cel-text-2)" }}>
                Tier: {tokenUsage.tier}
                {tokenUsage.model ? ` · ${tokenUsage.model}` : ""}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
