import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  Hand,
  MessageSquare,
  Plus,
  RefreshCw,
  Scale,
  Search,
  Zap,
} from "lucide-react";
import { api } from "../../api";
import { useWorkbenchStore } from "../../store";
import type { AuditLedgerEntry, OversightReport } from "../../types";
import { EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import { OrbitalBeacon, StatusChip } from "./CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type OversightBlackboardPaneProps } from "./types";

type SubView = "blackboard" | "audits";

const BB_KINDS = ["finding", "handoff", "directive", "warning", "remediation"] as const;
const BB_PRIORITIES = ["low", "normal", "high", "critical"] as const;

export function OversightBlackboardPane({ compact = false }: OversightBlackboardPaneProps) {
  const autonomyStatus = useWorkbenchStore((s) => s.autonomyStatus);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const blackboardItems = useWorkbenchStore((s) => s.blackboardItems);
  const auditEntries = useWorkbenchStore((s) => s.auditEntries);
  const oversightReports = useWorkbenchStore((s) => s.oversightReports);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);

  const updateAutonomyConfig = useWorkbenchStore((s) => s.updateAutonomyConfig);
  const startOversightAudit = useWorkbenchStore((s) => s.startOversightAudit);
  const startAutonomyPulse = useWorkbenchStore((s) => s.startAutonomyPulse);
  const postBlackboardItem = useWorkbenchStore((s) => s.postBlackboardItem);
  const refreshAutonomyDrawer = useWorkbenchStore((s) => s.refreshAutonomyDrawer);

  const autonomy = autonomyStatus ?? shadesStatus?.autonomy ?? null;
  const isLive = autonomy?.enabled ?? true;

  const [subView, setSubView] = useState<SubView>("blackboard");
  const [busyKey, setBusyKey] = useState<string | null>(null);

  // Blackboard filters & post form
  const [bbSearch, setBbSearch] = useState("");
  const [bbStatusFilter, setBbStatusFilter] = useState<string>("");
  const [bbShadeFilter, setBbShadeFilter] = useState<string>("");
  const [showPostForm, setShowPostForm] = useState(false);
  const [postTitle, setPostTitle] = useState("");
  const [postBody, setPostBody] = useState("");
  const [postKind, setPostKind] = useState<string>("directive");
  const [postPriority, setPostPriority] = useState<string>("normal");
  const [postTarget, setPostTarget] = useState<string>("");
  const [resolvingId, setResolvingId] = useState<string | null>(null);
  const [resolutionText, setResolutionText] = useState("");

  // Audit filters & server-filtered state
  const [auditSearch, setAuditSearch] = useState("");
  const [auditShadeFilter, setAuditShadeFilter] = useState("");
  const [unauditedOnly, setUnauditedOnly] = useState(false);
  const [flaggedOnly, setFlaggedOnly] = useState(false);
  const [filteredEntries, setFilteredEntries] = useState<AuditLedgerEntry[] | null>(null);
  const [filteredReports, setFilteredReports] = useState<OversightReport[] | null>(null);
  const [auditLoading, setAuditLoading] = useState(false);

  const activeAutoRun = useMemo(() => {
    const runs = Object.values(celestiaRuns).filter(
      (r) =>
        (r.kind === "oversight" || r.kind === "pulse") &&
        !["completed", "cancelled", "errored", "timed_out"].includes(r.phase)
    );
    runs.sort((a, b) => b.startedAtMs - a.startedAtMs);
    return runs[0];
  }, [celestiaRuns]);

  const loadFilteredAudits = useCallback(async () => {
    if (!unauditedOnly && !flaggedOnly && !auditShadeFilter) {
      setFilteredEntries(null);
      setFilteredReports(null);
      return;
    }
    setAuditLoading(true);
    try {
      const res = await api.celestiaAuditList({
        shade_id: auditShadeFilter || undefined,
        unaudited_only: unauditedOnly || undefined,
        flagged_only: flaggedOnly || undefined,
        limit: 40,
        reports_limit: 12,
      });
      setFilteredEntries(res.entries || []);
      setFilteredReports(res.reports || []);
    } catch {
      // Fall back to cached entries
    } finally {
      setAuditLoading(false);
    }
  }, [auditShadeFilter, unauditedOnly, flaggedOnly]);

  useEffect(() => {
    void refreshAutonomyDrawer(true);
  }, [refreshAutonomyDrawer]);

  useEffect(() => {
    if (subView === "audits") {
      void loadFilteredAudits();
    }
  }, [subView, loadFilteredAudits]);

  const handleToggleAutonomy = async () => {
    setBusyKey("toggle");
    try {
      await updateAutonomyConfig({ enabled: !isLive });
    } finally {
      setBusyKey(null);
    }
  };

  const handleRunAudit = async () => {
    setBusyKey("audit");
    try {
      await startOversightAudit({ trigger: "manual" });
    } finally {
      setBusyKey(null);
    }
  };

  const handlePulse = async (kind: "shade" | "conclave") => {
    setBusyKey(kind);
    try {
      await startAutonomyPulse({ kind });
    } finally {
      setBusyKey(null);
    }
  };

  const handleRefresh = async () => {
    setBusyKey("refresh");
    try {
      await refreshAutonomyDrawer(false);
      if (subView === "audits") await loadFilteredAudits();
    } finally {
      setBusyKey(null);
    }
  };

  const handlePostItem = async () => {
    const t = postTitle.trim();
    const b = postBody.trim();
    if (!t || !b) return;
    setBusyKey("post");
    try {
      const ok = await postBlackboardItem({
        action: "post",
        author_id: "heavenly_principles",
        title: t,
        body: b,
        kind: postKind,
        priority: postPriority,
        target_shade_id: postTarget || undefined,
      });
      if (ok) {
        setPostTitle("");
        setPostBody("");
        setPostTarget("");
        setShowPostForm(false);
      }
    } finally {
      setBusyKey(null);
    }
  };

  const handleClaim = async (itemId: string) => {
    setBusyKey(`claim:${itemId}`);
    try {
      await postBlackboardItem({
        action: "claim",
        item_id: itemId,
        author_id: "heavenly_principles",
      });
    } finally {
      setBusyKey(null);
    }
  };

  const handleResolve = async (itemId: string) => {
    setBusyKey(`resolve:${itemId}`);
    try {
      const ok = await postBlackboardItem({
        action: "resolve",
        item_id: itemId,
        author_id: "heavenly_principles",
        resolution: resolutionText.trim() || "Resolved via Oversight console",
      });
      if (ok) {
        setResolvingId(null);
        setResolutionText("");
      }
    } finally {
      setBusyKey(null);
    }
  };

  const visibleBlackboard = useMemo(() => {
    const q = bbSearch.trim().toLowerCase();
    return blackboardItems.filter((it) => {
      if (bbStatusFilter && it.status !== bbStatusFilter) return false;
      if (
        bbShadeFilter &&
        it.author_id !== bbShadeFilter &&
        it.target_shade_id !== bbShadeFilter
      ) {
        return false;
      }
      if (!q) return true;
      return (
        it.title.toLowerCase().includes(q) ||
        it.body.toLowerCase().includes(q) ||
        it.kind.toLowerCase().includes(q) ||
        it.author_id.toLowerCase().includes(q)
      );
    });
  }, [blackboardItems, bbSearch, bbStatusFilter, bbShadeFilter]);

  const effectiveEntries = filteredEntries ?? auditEntries;
  const effectiveReports = filteredReports ?? oversightReports;

  const visibleEntries = useMemo(() => {
    const q = auditSearch.trim().toLowerCase();
    return effectiveEntries.filter((e) => {
      if (!q) return true;
      return (
        e.tool_name.toLowerCase().includes(q) ||
        (e.summary || "").toLowerCase().includes(q) ||
        (e.args_preview || "").toLowerCase().includes(q) ||
        e.shade_id.toLowerCase().includes(q)
      );
    });
  }, [effectiveEntries, auditSearch]);

  const oversightSummaryLabel = autonomy?.last_oversight
    ? autonomy.last_oversight.findings_count > 0
      ? `${autonomy.last_oversight.findings_count} caught`
      : "Clean"
    : "Standby";

  const oversightTone =
    autonomy?.last_oversight?.status === "disciplined"
      ? "err"
      : autonomy?.last_oversight?.status === "remediated"
      ? "warn"
      : "ok";

  return (
    <div className={`space-y-3 ${compact ? "p-2.5" : "p-3"}`}>
      {/* Autonomy Control Header */}
      <div className="cel-panel p-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={busyKey === "toggle"}
              onClick={() => void handleToggleAutonomy()}
              aria-pressed={isLive}
              className="cel-btn px-2.5 py-1 text-[11px] font-mono"
              style={{
                borderColor: isLive ? "var(--cel-state-autonomy-line)" : "var(--cel-hairline)",
                backgroundColor: isLive ? "var(--cel-state-autonomy-soft)" : "var(--cel-elevated)",
                color: isLive ? "var(--cel-state-autonomy)" : "var(--cel-text-3)",
              }}
            >
              <span
                aria-hidden="true"
                className={`w-1.5 h-1.5 rounded-full ${isLive ? "cel-beacon-pulse" : ""}`}
                style={{
                  backgroundColor: isLive ? "var(--cel-state-autonomy)" : "var(--cel-text-4)",
                }}
              />
              Autonomy: {isLive ? "LIVE" : "PAUSED"}
            </button>

            <StatusChip label={oversightSummaryLabel} tone={oversightTone} size="sm" />
          </div>

          <button
            type="button"
            disabled={busyKey === "refresh"}
            onClick={() => void handleRefresh()}
            aria-label="Refresh oversight telemetry"
            className="cel-btn h-7 w-7 p-0"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${busyKey === "refresh" ? "animate-spin" : ""}`} />
          </button>
        </div>

        {/* Counts row */}
        <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono tabular-nums text-[var(--cel-text-3)]">
          <span>
            <strong style={{ color: "var(--cel-text-1)" }}>
              {autonomy?.unaudited_actions ?? 0}
            </strong>{" "}
            unaudited
          </span>
          <span>·</span>
          <span>
            <strong style={{ color: "var(--cel-text-1)" }}>
              {autonomy?.pending_hp_accords ?? 0}
            </strong>{" "}
            pending accords
          </span>
          <span>·</span>
          <span>
            <strong style={{ color: "var(--cel-text-1)" }}>
              {autonomy?.open_blackboard_count ??
                blackboardItems.filter((i) => i.status === "open").length}
            </strong>{" "}
            open bb
          </span>
        </div>

        {/* Trigger Actions */}
        <div className="flex flex-wrap gap-1.5 pt-1 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
          <button
            type="button"
            disabled={busyKey === "audit"}
            onClick={() => void handleRunAudit()}
            className="cel-btn cel-btn-gold px-2.5 py-1 text-[11px]"
          >
            <Scale className="w-3 h-3" />
            Run Audit
          </button>
          <button
            type="button"
            disabled={busyKey === "shade"}
            onClick={() => void handlePulse("shade")}
            className="cel-btn px-2.5 py-1 text-[11px]"
          >
            <Zap className="w-3 h-3" />
            Pulse Shade
          </button>
          <button
            type="button"
            disabled={busyKey === "conclave"}
            onClick={() => void handlePulse("conclave")}
            className="cel-btn px-2.5 py-1 text-[11px]"
          >
            <MessageSquare className="w-3 h-3" />
            Trigger Private Conclave
          </button>
        </div>

        {activeAutoRun && (
          <div
            className="flex items-center gap-2 px-2.5 py-1.5 rounded-[var(--cel-r-chip)] border text-[11px] font-mono"
            style={{
              backgroundColor: "var(--cel-cyan-soft)",
              borderColor: "var(--cel-cyan-line)",
              color: "var(--cel-cyan)",
            }}
          >
            <OrbitalBeacon phase={activeAutoRun.phase} size={14} />
            <span className="truncate">{activeAutoRun.statusDetail || activeAutoRun.label}</span>
          </div>
        )}
      </div>

      {/* Sub-view Tabs */}
      <div
        role="tablist"
        aria-label="Oversight views"
        className="flex items-center gap-1 p-1 rounded-[var(--cel-r-control)] border"
        style={{
          backgroundColor: "var(--cel-void)",
          borderColor: "var(--cel-hairline)",
        }}
      >
        <button
          type="button"
          role="tab"
          aria-selected={subView === "blackboard"}
          onClick={() => setSubView("blackboard")}
          className="flex-1 h-7 rounded-[var(--cel-r-chip)] text-[11px] font-medium transition"
          style={{
            backgroundColor: subView === "blackboard" ? "var(--cel-elevated)" : "transparent",
            color: subView === "blackboard" ? "var(--cel-text-1)" : "var(--cel-text-3)",
            boxShadow:
              subView === "blackboard" ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
          }}
        >
          Blackboard ({blackboardItems.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={subView === "audits"}
          onClick={() => setSubView("audits")}
          className="flex-1 h-7 rounded-[var(--cel-r-chip)] text-[11px] font-medium transition"
          style={{
            backgroundColor: subView === "audits" ? "var(--cel-elevated)" : "transparent",
            color: subView === "audits" ? "var(--cel-text-1)" : "var(--cel-text-3)",
            boxShadow:
              subView === "audits" ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
          }}
        >
          Audits ({effectiveEntries.length})
        </button>
      </div>

      {/* Shared Blackboard Tab */}
      {subView === "blackboard" && (
        <div className="space-y-2.5">
          <div className="flex items-center gap-1.5">
            <div className="relative flex-1 min-w-0">
              <Search className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--cel-text-4)]" />
              <input
                type="text"
                value={bbSearch}
                onChange={(e) => setBbSearch(e.target.value)}
                placeholder="Search blackboard..."
                aria-label="Search blackboard"
                className="cel-input w-full h-8 pl-8 pr-2.5"
              />
            </div>
            <button
              type="button"
              onClick={() => setShowPostForm((v) => !v)}
              aria-expanded={showPostForm}
              className={`cel-btn h-8 px-2.5 text-[11px] shrink-0 ${
                showPostForm ? "cel-btn-cyan" : "cel-btn-gold"
              }`}
            >
              <Plus className="w-3.5 h-3.5" />
              Post
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {["", "open", "claimed", "resolved"].map((st) => (
              <button
                key={st || "all"}
                type="button"
                onClick={() => setBbStatusFilter(st)}
                className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border text-[10px] font-mono uppercase transition"
                style={{
                  borderColor:
                    bbStatusFilter === st ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                  backgroundColor:
                    bbStatusFilter === st ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                  color: bbStatusFilter === st ? "var(--cel-cyan)" : "var(--cel-text-3)",
                }}
              >
                {st || "All"}
              </button>
            ))}
            <select
              aria-label="Filter blackboard by Shade"
              value={bbShadeFilter}
              onChange={(e) => setBbShadeFilter(e.target.value)}
              className="cel-input h-6 px-1.5 text-[10.5px] ml-auto"
            >
              <option value="">All Shades</option>
              <option value="heavenly_principles">Sovereign</option>
              {CELESTIA_SHADE_IDS.map((sid) => (
                <option key={sid} value={sid}>
                  {resolveEntityVisual(sid).name}
                </option>
              ))}
            </select>
          </div>

          {/* Post Blackboard Item Composer */}
          {showPostForm && (
            <div className="cel-panel p-2.5 space-y-2">
              <div className="cel-telemetry">New Blackboard Item</div>
              <input
                type="text"
                value={postTitle}
                onChange={(e) => setPostTitle(e.target.value)}
                placeholder="Item title..."
                aria-label="Blackboard item title"
                className="cel-input w-full h-8 px-2.5"
              />
              <textarea
                rows={2}
                value={postBody}
                onChange={(e) => setPostBody(e.target.value)}
                placeholder="Directive, handoff, or finding details..."
                aria-label="Blackboard item body"
                className="cel-input w-full p-2 resize-y"
              />
              <div className="grid grid-cols-3 gap-1.5">
                <select
                  aria-label="Blackboard item kind"
                  value={postKind}
                  onChange={(e) => setPostKind(e.target.value)}
                  className="cel-input h-7 px-1.5 text-[11px]"
                >
                  {BB_KINDS.map((k) => (
                    <option key={k} value={k}>
                      {k}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="Blackboard item priority"
                  value={postPriority}
                  onChange={(e) => setPostPriority(e.target.value)}
                  className="cel-input h-7 px-1.5 text-[11px]"
                >
                  {BB_PRIORITIES.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="Target Shade"
                  value={postTarget}
                  onChange={(e) => setPostTarget(e.target.value)}
                  className="cel-input h-7 px-1.5 text-[11px]"
                >
                  <option value="">Any Shade</option>
                  {CELESTIA_SHADE_IDS.map((sid) => (
                    <option key={sid} value={sid}>
                      {resolveEntityVisual(sid).shortName}
                    </option>
                  ))}
                </select>
              </div>
              <div className="flex justify-end gap-1.5">
                <button
                  type="button"
                  onClick={() => setShowPostForm(false)}
                  className="cel-btn px-2.5 py-1 text-[11px]"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={busyKey === "post" || !postTitle.trim() || !postBody.trim()}
                  onClick={() => void handlePostItem()}
                  className="cel-btn cel-btn-gold px-2.5 py-1 text-[11px] font-semibold"
                >
                  Post Item
                </button>
              </div>
            </div>
          )}

          {/* Blackboard Items */}
          <div className="space-y-2">
            {visibleBlackboard.length === 0 ? (
              <div className="cel-panel p-4 text-center text-[11.5px] text-[var(--cel-text-3)]">
                No matching blackboard items.
              </div>
            ) : (
              visibleBlackboard.map((it) => {
                const statusTone =
                  it.status === "resolved"
                    ? "ok"
                    : it.status === "claimed"
                    ? "cyan"
                    : it.priority === "critical" || it.priority === "high"
                    ? "warn"
                    : "neutral";
                return (
                  <div key={it.id} className="cel-panel p-2.5 space-y-1.5">
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <EntitySigil entityId={it.author_id} size={12} className="shrink-0" />
                        <span className="text-[12px] font-semibold truncate text-[var(--cel-text-1)]">
                          {it.title}
                        </span>
                      </div>
                      <StatusChip label={it.status} tone={statusTone} size="sm" />
                    </div>
                    <p className="text-[11.5px] leading-relaxed text-[var(--cel-text-2)] whitespace-pre-wrap">
                      {it.body}
                    </p>
                    <div className="flex flex-wrap items-center gap-1.5 text-[10px] font-mono text-[var(--cel-text-3)]">
                      <span>{it.kind.toUpperCase()}</span>
                      <span>·</span>
                      <span>{it.priority.toUpperCase()}</span>
                      {it.target_shade_id && (
                        <>
                          <span>·</span>
                          <span>→ {resolveEntityVisual(it.target_shade_id).shortName}</span>
                        </>
                      )}
                      {it.claimed_by && (
                        <>
                          <span>·</span>
                          <span style={{ color: "var(--cel-cyan)" }}>
                            claimed by {resolveEntityVisual(it.claimed_by).shortName}
                          </span>
                        </>
                      )}
                    </div>

                    {it.resolution && (
                      <div
                        className="px-2 py-1 rounded-[var(--cel-r-chip)] border text-[11px]"
                        style={{
                          backgroundColor: "var(--cel-state-ok-soft)",
                          borderColor: "var(--cel-state-ok-line)",
                          color: "var(--cel-state-ok)",
                        }}
                      >
                        Resolved: {it.resolution}
                      </div>
                    )}

                    {it.status !== "resolved" && (
                      <div className="pt-1 border-t space-y-1.5" style={{ borderColor: "var(--cel-hairline)" }}>
                        <div className="flex flex-wrap items-center gap-1.5">
                          {it.status === "open" && (
                            <button
                              type="button"
                              disabled={busyKey === `claim:${it.id}`}
                              onClick={() => void handleClaim(it.id)}
                              className="cel-btn px-2 py-0.5 text-[10.5px]"
                            >
                              <Hand className="w-3 h-3" />
                              Claim
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => {
                              setResolvingId(resolvingId === it.id ? null : it.id);
                              setResolutionText("");
                            }}
                            className="cel-btn cel-btn-cyan px-2 py-0.5 text-[10.5px]"
                          >
                            <CheckCircle2 className="w-3 h-3" />
                            Resolve
                          </button>
                        </div>
                        {resolvingId === it.id && (
                          <div className="flex items-center gap-1.5">
                            <input
                              type="text"
                              value={resolutionText}
                              onChange={(e) => setResolutionText(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") void handleResolve(it.id);
                              }}
                              placeholder="Resolution summary..."
                              aria-label="Resolution summary"
                              className="cel-input flex-1 h-7 px-2 text-[11px]"
                            />
                            <button
                              type="button"
                              disabled={busyKey === `resolve:${it.id}`}
                              onClick={() => void handleResolve(it.id)}
                              className="cel-btn cel-btn-gold h-7 px-2 text-[11px]"
                            >
                              Confirm
                            </button>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Oversight Reports & Audit Ledger Tab */}
      {subView === "audits" && (
        <div className="space-y-3">
          <div className="relative">
            <Search className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2 text-[var(--cel-text-4)]" />
            <input
              type="text"
              value={auditSearch}
              onChange={(e) => setAuditSearch(e.target.value)}
              placeholder="Search tool, summary, or Shade..."
              aria-label="Search audit ledger"
              className="cel-input w-full h-8 pl-8 pr-2.5"
            />
          </div>

          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <label className="inline-flex items-center gap-1.5 cursor-pointer text-[var(--cel-text-2)]">
              <input
                type="checkbox"
                checked={unauditedOnly}
                onChange={(e) => setUnauditedOnly(e.target.checked)}
                className="accent-[var(--cel-cyan)]"
              />
              <span>Unaudited</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer text-[var(--cel-text-2)]">
              <input
                type="checkbox"
                checked={flaggedOnly}
                onChange={(e) => setFlaggedOnly(e.target.checked)}
                className="accent-[var(--cel-state-warn)]"
              />
              <span>Flagged</span>
            </label>
            <select
              aria-label="Filter audits by Shade"
              value={auditShadeFilter}
              onChange={(e) => setAuditShadeFilter(e.target.value)}
              className="cel-input h-6 px-1.5 text-[10.5px] ml-auto"
            >
              <option value="">All Shades</option>
              {CELESTIA_SHADE_IDS.map((sid) => (
                <option key={sid} value={sid}>
                  {resolveEntityVisual(sid).name}
                </option>
              ))}
            </select>
          </div>

          {auditLoading && (
            <div className="text-[11px] font-mono text-[var(--cel-text-3)]">
              Filtering ledger...
            </div>
          )}

          {/* Oversight Reports */}
          <div className="space-y-1.5">
            <div className="cel-telemetry">Oversight Reports ({effectiveReports.length})</div>
            {effectiveReports.length === 0 ? (
              <div className="cel-panel p-3 text-[11.5px] text-[var(--cel-text-3)]">
                No oversight audits recorded yet.
              </div>
            ) : (
              effectiveReports.slice(0, 8).map((rep) => (
                <div key={rep.audit_id} className="cel-panel p-2.5 space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11.5px] font-mono font-semibold text-[var(--cel-text-1)] truncate">
                      {rep.audit_id}
                    </span>
                    <StatusChip
                      label={rep.status}
                      tone={
                        rep.status === "clean"
                          ? "ok"
                          : rep.status === "disciplined"
                          ? "err"
                          : "warn"
                      }
                    />
                  </div>
                  <div className="text-[10.5px] font-mono tabular-nums text-[var(--cel-text-3)]">
                    {rep.actions_audited} audited · {rep.findings_count} finding(s) · {rep.trigger}
                  </div>
                  {rep.remediations?.length > 0 && (
                    <div className="text-[10.5px]" style={{ color: "var(--cel-state-warn)" }}>
                      Remediated by:{" "}
                      {rep.remediations.flatMap((r) => r.remediation_shades).join(", ")}
                    </div>
                  )}
                </div>
              ))
            )}
          </div>

          {/* Audit Ledger Entries */}
          <div className="space-y-1.5">
            <div className="cel-telemetry">Action Ledger ({visibleEntries.length})</div>
            {visibleEntries.length === 0 ? (
              <div className="cel-panel p-3 text-[11.5px] text-[var(--cel-text-3)]">
                No matching audit entries.
              </div>
            ) : (
              visibleEntries.map((en) => {
                const verdictTone =
                  en.verdict === "confirmed_damage" || en.denied || !en.ok
                    ? "err"
                    : en.verdict === "minor_misuse"
                    ? "warn"
                    : en.audited
                    ? "ok"
                    : "neutral";
                const verdictLabel = en.denied
                  ? "DENIED"
                  : !en.ok
                  ? "ERROR"
                  : en.verdict
                  ? en.verdict.replace(/_/g, " ")
                  : en.audited
                  ? "AUDITED"
                  : "PENDING";
                return (
                  <div key={en.id} className="cel-panel p-2.5 space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-1.5 text-[11.5px] font-mono font-semibold text-[var(--cel-text-1)] truncate">
                        <EntitySigil entityId={en.shade_id} size={12} className="shrink-0" />
                        {en.tool_name}
                      </span>
                      <StatusChip label={verdictLabel} tone={verdictTone} />
                    </div>
                    {(en.summary || en.args_preview || en.error) && (
                      <div className="text-[11px] text-[var(--cel-text-2)] line-clamp-2">
                        {en.error || en.summary || en.args_preview}
                      </div>
                    )}
                    <div className="text-[10px] font-mono text-[var(--cel-text-4)]">
                      {en.source} · {en.mutating ? "mutating" : "read-only"}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}
