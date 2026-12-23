import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Crown,
  FileText,
  Gavel,
  Plus,
  RefreshCw,
  Scale,
  ShieldAlert,
  Stamp,
  ThumbsDown,
  ThumbsUp,
  XCircle,
} from "lucide-react";
import { api } from "../../../api";
import { useWorkbenchStore } from "../../../store";
import type {
  ParliamentBill,
  ParliamentLaw,
  ParliamentStatusResponse,
  ThroneComplaint,
} from "../../../types";
import { EntityMedallion, resolveEntityVisual } from "../../EntityVisuals";
import { StatusChip } from "../CelestiaPrimitives";
import { CELESTIA_SHADE_IDS, type CelestiaModuleSlotProps } from "../types";

const EFFECT_LABELS: Record<string, string> = {
  general_statute: "General Statute",
  mandatory_attendance: "Mandatory Conclave Attendance (+35 RSVP)",
  handoff_courtesy: "Handoff Courtesy Shield (+20 RSVP & Censure Guard)",
  soft_cap_adjustment: "Token Soft-Cap Adjustment",
  rivalry_truce: "Statutory Rivalry Truce (+15 Bonds)",
  repeal_law: "Repeal Prior Law",
};

const REMEDY_OPTIONS = [
  { value: "warn", label: "Sovereign Warning" },
  { value: "mediate", label: "Mandate Mediation" },
  { value: "censure", label: "Tribunal Censure" },
  { value: "pardon_complainant", label: "Restore Complainant & Warn Accused" },
] as const;

export function ParliamentWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);
  const refreshShadesStatus = useWorkbenchStore((s) => s.refreshShadesStatus);

  const [parliament, setParliament] = useState<ParliamentStatusResponse | null>(
    shadesStatus?.parliament ?? null
  );
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [bannerError, setBannerError] = useState<string | null>(null);
  const [sectionFilter, setSectionFilter] = useState<"all" | "legislation" | "complaints">("all");

  // New Bill form state
  const [billOpen, setBillOpen] = useState(false);
  const [sponsorId, setSponsorId] = useState<string>("reason");
  const [billTitle, setBillTitle] = useState("");
  const [billClause, setBillClause] = useState("");
  const [effectKind, setEffectKind] = useState<string>("mandatory_attendance");
  const [dailyCapParam, setDailyCapParam] = useState<number>(600000);
  const [autoThroneStamp, setAutoThroneStamp] = useState<boolean>(false);

  // New Throne Complaint form state
  const [complaintOpen, setComplaintOpen] = useState(false);
  const [complainantId, setComplainantId] = useState<string>("death");
  const [accusedId, setAccusedId] = useState<string>("life");
  const [grievance, setGrievance] = useState("");
  const [evidence, setEvidence] = useState("");
  const [requestedRemedy, setRequestedRemedy] = useState<string>("warn");
  const [autoJudgeComplaint, setAutoJudgeComplaint] = useState<boolean>(true);

  const isCompact = density === "compact" || isCompactStage;

  const fetchParliament = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        const res = await api.shadesParliamentStatus();
        if (res?.ok) {
          setParliament(res);
          setBannerError(null);
        }
      } catch (err) {
        if (!silent) {
          setBannerError(err instanceof Error ? err.message : "Failed loading Celestia Parliament");
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    if (shadesStatus?.parliament) {
      setParliament(shadesStatus.parliament);
    }
  }, [shadesStatus?.parliament]);

  useEffect(() => {
    void fetchParliament(Boolean(parliament));
  }, [celestiaVersion]); // eslint-disable-line react-hooks/exhaustive-deps

  const activeLaws: ParliamentLaw[] = useMemo(
    () => parliament?.active_laws ?? [],
    [parliament]
  );
  const bills: ParliamentBill[] = useMemo(() => parliament?.bills ?? [], [parliament]);
  const complaints: ThroneComplaint[] = useMemo(
    () => parliament?.complaints ?? [],
    [parliament]
  );

  const handleProposeBill = async () => {
    const cleanTitle = billTitle.trim();
    const cleanClause = billClause.trim();
    if (!cleanTitle || !cleanClause) return;
    setBusyId("propose_bill");
    setBannerError(null);
    try {
      const effect_params: Record<string, unknown> = {};
      if (effectKind === "soft_cap_adjustment") {
        effect_params.daily_soft_cap_tokens = dailyCapParam;
      }
      await api.proposeParliamentBill({
        sponsor_id: sponsorId,
        title: cleanTitle,
        clause: cleanClause,
        effect_kind: effectKind,
        effect_params,
        auto_vote: true,
        auto_throne_review: autoThroneStamp,
      });
      setBillTitle("");
      setBillClause("");
      setBillOpen(false);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed proposing Parliamentary Bill");
    } finally {
      setBusyId(null);
    }
  };

  const handleProposeRepeal = async (law: ParliamentLaw) => {
    setBusyId(`repeal_${law.id}`);
    setBannerError(null);
    try {
      await api.proposeParliamentBill({
        sponsor_id: "user",
        title: `Repeal ${law.title} (${law.id})`,
        clause: `Formally repeal enacted Statute [${law.id}] ('${law.title}') and lift its active governance directive.`,
        effect_kind: "repeal_law",
        effect_params: { target_law_id: law.id },
        auto_vote: true,
        auto_throne_review: false,
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed proposing repeal bill");
    } finally {
      setBusyId(null);
    }
  };

  const handleThroneStamp = async (billId: string, decision?: "approve" | "veto") => {
    setBusyId(`stamp_${billId}_${decision || "auto"}`);
    setBannerError(null);
    try {
      await api.stampParliamentBill(billId, {
        decision,
        actor: decision ? "user" : "heavenly_principles",
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Throne stamp failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleFileComplaint = async () => {
    const cleanGrievance = grievance.trim();
    if (!cleanGrievance || complainantId === accusedId) return;
    setBusyId("file_complaint");
    setBannerError(null);
    try {
      await api.fileThroneComplaint({
        complainant_id: complainantId,
        accused_shade_id: accusedId,
        grievance: cleanGrievance,
        evidence: evidence.trim(),
        requested_remedy: requestedRemedy,
        auto_adjudicate: autoJudgeComplaint,
      });
      setGrievance("");
      setEvidence("");
      setComplaintOpen(false);
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Failed filing Throne complaint");
    } finally {
      setBusyId(null);
    }
  };

  const handleAdjudicateComplaint = async (
    complaintId: string,
    decision?: "no_intervention" | "sovereign_warning" | "mandate_mediation" | "tribunal_intervention"
  ) => {
    setBusyId(`rule_${complaintId}_${decision || "auto"}`);
    setBannerError(null);
    try {
      await api.adjudicateThroneComplaint(complaintId, {
        decision,
        actor: decision ? "user" : "heavenly_principles",
      });
      await Promise.all([fetchParliament(true), refreshShadesStatus?.(true)]);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : "Complaint ruling failed");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="h-full overflow-y-auto p-3 md:p-4 space-y-4">
      {/* Constitutional Header */}
      <section
        className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
        style={{
          backgroundColor: "var(--cel-surface)",
          borderColor: "var(--cel-gold-line)",
        }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 min-w-0">
            <div
              className="w-8 h-8 rounded-[var(--cel-r-control)] border flex items-center justify-center shrink-0"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Scale className="w-4 h-4" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <h2 className="text-[14px] font-semibold tracking-tight" style={{ color: "var(--cel-text-1)" }}>
                  Celestia Parliament &amp; Throne Petitions
                </h2>
                <StatusChip label=">=50% Majority + Throne Stamp" tone="gold" />
              </div>
              <p className="text-[11.5px] truncate" style={{ color: "var(--cel-text-2)" }}>
                Active Shades pass Bills by &ge;50% floor vote; The Heavenly Principles grants the Final Stamp of Approval and judges sibling complaints.
              </p>
            </div>
          </div>

          <div className="flex items-center gap-1.5 flex-wrap">
            <button
              type="button"
              onClick={() => {
                setBillOpen((v) => !v);
                setComplaintOpen(false);
              }}
              className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 transition hover:opacity-90"
              style={{
                backgroundColor: "var(--cel-cyan-soft)",
                borderColor: "var(--cel-cyan-line)",
                color: "var(--cel-cyan)",
              }}
            >
              <Plus className="w-3.5 h-3.5" />
              Propose Bill
            </button>
            <button
              type="button"
              onClick={() => {
                setComplaintOpen((v) => !v);
                setBillOpen(false);
              }}
              className="px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] font-medium inline-flex items-center gap-1.5 transition hover:opacity-90"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Gavel className="w-3.5 h-3.5" />
              File Throne Complaint
            </button>
            <button
              type="button"
              onClick={() => void fetchParliament(false)}
              disabled={loading}
              title="Refresh Parliament & Petitions"
              className="px-2 py-1.5 rounded-[var(--cel-r-control)] border text-[11.5px] inline-flex items-center gap-1 transition hover:bg-[var(--cel-hover)]"
              style={{
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-2)",
              }}
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        {/* Summary Metrics & Filter Bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t" style={{ borderColor: "var(--cel-hairline)" }}>
          <div className="flex items-center gap-3 flex-wrap font-mono text-[11px]">
            <span style={{ color: "var(--cel-state-ok)" }}>
              Enacted Laws: <strong>{parliament?.active_laws_count ?? activeLaws.length}</strong>
            </span>
            <span style={{ color: "var(--cel-gold)" }}>
              Awaiting Throne Stamp: <strong>{parliament?.pending_throne_bills_count ?? 0}</strong>
            </span>
            <span style={{ color: "var(--cel-cyan)" }}>
              Bills Logged: <strong>{bills.length}</strong>
            </span>
            <span style={{ color: "var(--cel-iris)" }}>
              Complaints: <strong>{complaints.length}</strong> ({parliament?.open_complaints_count ?? 0} open)
            </span>
          </div>

          <div className="flex items-center gap-1">
            {(
              [
                { id: "all", label: "All Chambers" },
                { id: "legislation", label: "Laws & Bills" },
                { id: "complaints", label: "Throne Complaints" },
              ] as const
            ).map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setSectionFilter(f.id)}
                className="px-2 py-1 rounded-[var(--cel-r-control)] text-[11px] font-medium border transition"
                style={{
                  backgroundColor: sectionFilter === f.id ? "var(--cel-elevated)" : "transparent",
                  borderColor: sectionFilter === f.id ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                  color: sectionFilter === f.id ? "var(--cel-text-1)" : "var(--cel-text-3)",
                }}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>
      </section>

      {bannerError && (
        <div
          className="px-3 py-2 rounded-[var(--cel-r-control)] border text-[11.5px] flex items-center gap-2"
          style={{
            backgroundColor: "var(--cel-state-err-soft)",
            borderColor: "var(--cel-state-err-line)",
            color: "var(--cel-state-err)",
          }}
        >
          <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
          <span>{bannerError}</span>
        </div>
      )}

      {/* Propose Parliamentary Bill Drawer */}
      {billOpen && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-cyan-line)",
          }}
        >
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
              Introduce Parliamentary Bill (&ge;50% Shade Floor Vote &rarr; Throne Final Stamp)
            </span>
            <button
              type="button"
              onClick={() => setBillOpen(false)}
              className="text-[11px]"
              style={{ color: "var(--cel-text-3)" }}
            >
              Close
            </button>
          </div>

          <div className={`grid gap-2.5 ${isCompact ? "grid-cols-1" : "grid-cols-2"}`}>
            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Sponsoring Seat</span>
              <select
                value={sponsorId}
                onChange={(e) => setSponsorId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              >
                {CELESTIA_SHADE_IDS.map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} ({meta.title})
                    </option>
                  );
                })}
                <option value="user">The User (Human Partner)</option>
                <option value="heavenly_principles">The Heavenly Principles (Crown Bill)</option>
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Statutory Governance Hook</span>
              <select
                value={effectKind}
                onChange={(e) => setEffectKind(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              >
                {Object.entries(EFFECT_LABELS)
                  .filter(([k]) => k !== "repeal_law")
                  .map(([k, lbl]) => (
                    <option key={k} value={k}>
                      {lbl}
                    </option>
                  ))}
              </select>
            </label>
          </div>

          {effectKind === "soft_cap_adjustment" && (
            <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Proposed Daily Soft Cap per Shade (tokens)</span>
              <input
                type="number"
                min={150000}
                max={2000000}
                step={50000}
                value={dailyCapParam}
                onChange={(e) => setDailyCapParam(Number(e.target.value) || 600000)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-mono"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              />
            </label>
          )}

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Bill Title</span>
            <input
              type="text"
              value={billTitle}
              onChange={(e) => setBillTitle(e.target.value)}
              placeholder="e.g., Remediation Conclave Attendance Act"
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-1)",
              }}
            />
          </label>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Binding Statutory Clause</span>
            <textarea
              rows={2}
              value={billClause}
              onChange={(e) => setBillClause(e.target.value)}
              placeholder="All active Shades summoned to an incident or remediation Conclave shall attend in good faith unless excused by The Throne."
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-1)",
              }}
            />
          </label>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-[11.5px] cursor-pointer" style={{ color: "var(--cel-text-2)" }}>
              <input
                type="checkbox"
                checked={autoThroneStamp}
                onChange={(e) => setAutoThroneStamp(e.target.checked)}
              />
              <span>Have The Heavenly Principles immediately rule on Throne Stamp if floor vote passes (&ge;50%)</span>
            </label>

            <button
              type="button"
              disabled={busyId === "propose_bill" || !billTitle.trim() || !billClause.trim()}
              onClick={() => void handleProposeBill()}
              className="px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              style={{
                backgroundColor: "var(--cel-cyan-soft)",
                borderColor: "var(--cel-cyan-line)",
                color: "var(--cel-cyan)",
              }}
            >
              <Scale className="w-3.5 h-3.5" />
              {busyId === "propose_bill" ? "Calling Floor Vote..." : "Call Floor Vote"}
            </button>
          </div>
        </section>
      )}

      {/* File Throne Complaint Drawer */}
      {complaintOpen && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-3"
          style={{
            backgroundColor: "var(--cel-elevated)",
            borderColor: "var(--cel-gold-line)",
          }}
        >
          <div className="flex items-center justify-between">
            <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
              Lodge Shade Complaint Before The Throne
            </span>
            <button
              type="button"
              onClick={() => setComplaintOpen(false)}
              className="text-[11px]"
              style={{ color: "var(--cel-text-3)" }}
            >
              Close
            </button>
          </div>

          <div className={`grid gap-2.5 ${isCompact ? "grid-cols-1" : "grid-cols-3"}`}>
            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Complaining Shade</span>
              <select
                value={complainantId}
                onChange={(e) => setComplainantId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              >
                {CELESTIA_SHADE_IDS.map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} (@{sid})
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Accused Shade</span>
              <select
                value={accusedId}
                onChange={(e) => setAccusedId(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              >
                {CELESTIA_SHADE_IDS.filter((sid) => sid !== complainantId).map((sid) => {
                  const meta = resolveEntityVisual(sid);
                  return (
                    <option key={sid} value={sid}>
                      {meta.name} (@{sid})
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
              <span>Requested Remedy</span>
              <select
                value={requestedRemedy}
                onChange={(e) => setRequestedRemedy(e.target.value)}
                className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-1)",
                }}
              >
                {REMEDY_OPTIONS.map((r) => (
                  <option key={r.value} value={r.value}>
                    {r.label}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Grievance Allegation</span>
            <textarea
              rows={2}
              value={grievance}
              onChange={(e) => setGrievance(e.target.value)}
              placeholder="e.g., Ghosted two remediation Conclaves and spurned a critical domain handoff without cause."
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-1)",
              }}
            />
          </label>

          <label className="block space-y-1 text-[11px]" style={{ color: "var(--cel-text-2)" }}>
            <span>Supporting Evidence / Receipt IDs (optional)</span>
            <input
              type="text"
              value={evidence}
              onChange={(e) => setEvidence(e.target.value)}
              placeholder="e.g., mtg_1db19692, bb_f5ef6902, edict_0010"
              className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-mono"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-1)",
              }}
            />
          </label>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 text-[11.5px] cursor-pointer" style={{ color: "var(--cel-text-2)" }}>
              <input
                type="checkbox"
                checked={autoJudgeComplaint}
                onChange={(e) => setAutoJudgeComplaint(e.target.checked)}
              />
              <span>Have The Heavenly Principles adjudicate immediately</span>
            </label>

            <button
              type="button"
              disabled={busyId === "file_complaint" || grievance.trim().length < 8 || complainantId === accusedId}
              onClick={() => void handleFileComplaint()}
              className="px-3 py-1.5 rounded-[var(--cel-r-control)] border text-[12px] font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
              style={{
                backgroundColor: "var(--cel-gold-soft)",
                borderColor: "var(--cel-gold-line)",
                color: "var(--cel-gold)",
              }}
            >
              <Gavel className="w-3.5 h-3.5" />
              {busyId === "file_complaint" ? "Submitting to Throne..." : "Submit Petition to Throne"}
            </button>
          </div>
        </section>
      )}

      {/* SECTION 1: ENACTED CELESTIAL LAWS */}
      {sectionFilter !== "complaints" && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Stamp className="w-4 h-4" style={{ color: "var(--cel-state-ok)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Enacted Celestial Laws ({activeLaws.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              Injected into all Shade prompts &amp; enforced live
            </span>
          </div>

          {activeLaws.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-3)",
              }}
            >
              No Parliamentary Laws enacted yet. Shades may propose statutes autonomously or you can introduce a Bill above.
            </div>
          ) : (
            <div className="space-y-2">
              {activeLaws.map((law) => (
                <div
                  key={law.id}
                  className="rounded-[var(--cel-r-control)] border p-3 space-y-1.5"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderColor: "var(--cel-state-ok-line)",
                  }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {law.sponsor_id && law.sponsor_id !== "user" && (
                        <EntityMedallion entityId={law.sponsor_id} size="xs" />
                      )}
                      <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-gold)" }}>
                        [{law.id}]
                      </span>
                      <span className="text-[13px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                        {law.title}
                      </span>
                    </div>

                    <div className="flex items-center gap-1.5 flex-wrap">
                      <StatusChip
                        label={`${law.aye_count}/${law.eligible_voters} Ayes (${law.aye_pct}%)`}
                        tone="ok"
                      />
                      <StatusChip label="Throne Stamped" tone="gold" />
                      <button
                        type="button"
                        disabled={busyId === `repeal_${law.id}`}
                        onClick={() => void handleProposeRepeal(law)}
                        className="px-2 py-0.5 rounded text-[10.5px] border transition hover:bg-[var(--cel-hover)]"
                        style={{
                          borderColor: "var(--cel-hairline)",
                          color: "var(--cel-text-3)",
                        }}
                      >
                        Propose Repeal
                      </button>
                    </div>
                  </div>

                  <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                    {law.clause}
                  </p>

                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]" style={{ color: "var(--cel-text-3)" }}>
                    <span>
                      Sponsor: <strong style={{ color: "var(--cel-text-2)" }}>{law.sponsor_name}</strong> · Effect:{" "}
                      <span className="font-mono">{EFFECT_LABELS[law.effect_kind] || law.effect_kind}</span>
                    </span>
                    {law.throne_rationale && (
                      <span className="italic truncate max-w-md" title={law.throne_rationale}>
                        Throne: &ldquo;{law.throne_rationale}&rdquo;
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* SECTION 2: PARLIAMENTARY FLOOR & BILL VOTES */}
      {sectionFilter !== "complaints" && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <FileText className="w-4 h-4" style={{ color: "var(--cel-cyan)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Parliamentary Bills &amp; Floor Roll-Call ({bills.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              Threshold: &ge;50% active Shades + Throne Royal Assent
            </span>
          </div>

          {bills.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-3)",
              }}
            >
              No Parliamentary Bills have been introduced yet.
            </div>
          ) : (
            <div className="space-y-2.5">
              {bills.map((bill) => {
                const tally = bill.tally;
                const statusTone =
                  bill.status === "enacted"
                    ? "ok"
                    : bill.status === "awaiting_throne_stamp"
                    ? "gold"
                    : bill.status === "vetoed_by_throne" || bill.status === "rejected_by_parliament"
                    ? "err"
                    : "cyan";

                return (
                  <div
                    key={bill.id}
                    className="rounded-[var(--cel-r-control)] border p-3 space-y-2.5"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor:
                        bill.status === "awaiting_throne_stamp"
                          ? "var(--cel-gold-line)"
                          : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        {bill.sponsor_id && bill.sponsor_id !== "user" && (
                          <EntityMedallion entityId={bill.sponsor_id} size="xs" />
                        )}
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          [{bill.id}]
                        </span>
                        <span className="text-[13px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                          {bill.title}
                        </span>
                      </div>

                      <div className="flex items-center gap-1.5 flex-wrap">
                        <StatusChip
                          label={`${tally.aye_count}/${tally.eligible_voters} Ayes (${tally.aye_pct}% · need ${tally.required_ayes})`}
                          tone={tally.passed_parliament ? "ok" : "warn"}
                        />
                        <StatusChip
                          label={bill.status.replace(/_/g, " ").toUpperCase()}
                          tone={statusTone}
                        />
                      </div>
                    </div>

                    <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                      {bill.clause}
                    </p>

                    {/* Individual Shade Roll-Call Votes */}
                    <div className={`grid gap-1.5 ${isCompact ? "grid-cols-1" : "grid-cols-2 lg:grid-cols-3"}`}>
                      {Object.values(bill.votes || {}).map((v) => {
                        const isAye = v.vote === "aye";
                        return (
                          <div
                            key={v.shade_id}
                            className="px-2 py-1.5 rounded border text-[11px] flex items-start gap-2"
                            style={{
                              backgroundColor: "var(--cel-surface)",
                              borderColor: isAye ? "var(--cel-state-ok-line)" : "var(--cel-state-err-line)",
                            }}
                          >
                            <EntityMedallion entityId={v.shade_id} size="xs" />
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center justify-between gap-1">
                                <span className="font-medium" style={{ color: "var(--cel-text-1)" }}>
                                  {v.shade_name}
                                </span>
                                <span
                                  className="font-mono text-[10px] inline-flex items-center gap-0.5 font-semibold"
                                  style={{
                                    color: isAye ? "var(--cel-state-ok)" : "var(--cel-state-err)",
                                  }}
                                >
                                  {isAye ? <ThumbsUp className="w-2.5 h-2.5" /> : <ThumbsDown className="w-2.5 h-2.5" />}
                                  {v.vote.toUpperCase()}
                                </span>
                              </div>
                              <p className="text-[10.5px] line-clamp-2" style={{ color: "var(--cel-text-3)" }} title={v.reason}>
                                {v.reason}
                              </p>
                            </div>
                          </div>
                        );
                      })}
                    </div>

                    {/* Throne Final Stamp Controls when passed >=50% */}
                    {bill.status === "awaiting_throne_stamp" && (
                      <div
                        className="pt-2 border-t flex flex-wrap items-center justify-between gap-2"
                        style={{ borderColor: "var(--cel-gold-line)" }}
                      >
                        <div className="flex items-center gap-1.5 text-[11.5px]" style={{ color: "var(--cel-gold)" }}>
                          <Crown className="w-3.5 h-3.5" />
                          <span>Passed &ge;50% Parliament majority — awaiting Final Stamp from The Throne:</span>
                        </div>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, undefined)}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{
                              backgroundColor: "var(--cel-gold-soft)",
                              borderColor: "var(--cel-gold-line)",
                              color: "var(--cel-gold)",
                            }}
                          >
                            <Crown className="w-3 h-3" />
                            Let Heavenly Principles Judge
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, "approve")}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{
                              backgroundColor: "var(--cel-state-ok-soft)",
                              borderColor: "var(--cel-state-ok-line)",
                              color: "var(--cel-state-ok)",
                            }}
                          >
                            <CheckCircle2 className="w-3 h-3" />
                            Stamp Royal Assent
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleThroneStamp(bill.id, "veto")}
                            className="px-2.5 py-1 rounded-[var(--cel-r-control)] border text-[11px] font-medium inline-flex items-center gap-1"
                            style={{
                              backgroundColor: "var(--cel-state-err-soft)",
                              borderColor: "var(--cel-state-err-line)",
                              color: "var(--cel-state-err)",
                            }}
                          >
                            <XCircle className="w-3 h-3" />
                            Royal Veto
                          </button>
                        </div>
                      </div>
                    )}

                    {bill.throne_rationale && (
                      <div className="text-[11px] pt-1" style={{ color: "var(--cel-text-3)" }}>
                        <strong style={{ color: "var(--cel-gold)" }}>Throne Verdict:</strong> {bill.throne_rationale}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* SECTION 3: SHADE-TO-THRONE COMPLAINTS & SOVEREIGN INTERVENTION RULINGS */}
      {sectionFilter !== "legislation" && (
        <section
          className="rounded-[var(--cel-r-card)] border p-3.5 space-y-2.5"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <ShieldAlert className="w-4 h-4" style={{ color: "var(--cel-gold)" }} />
              <h3 className="text-[12.5px] font-semibold uppercase tracking-[0.06em]" style={{ color: "var(--cel-text-1)" }}>
                Throne Complaints &amp; Sovereign Rulings ({complaints.length})
              </h3>
            </div>
            <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
              Shades petition The Throne; Throne decides whether to intervene
            </span>
          </div>

          {complaints.length === 0 ? (
            <div
              className="rounded-[var(--cel-r-control)] border p-3 text-[12px]"
              style={{
                backgroundColor: "var(--cel-deck)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-3)",
              }}
            >
              No Shade complaints lodged with The Throne yet.
            </div>
          ) : (
            <div className="space-y-2.5">
              {complaints.map((cmp) => {
                const ruling = cmp.ruling;
                const decisionTone = !ruling
                  ? "warn"
                  : ruling.decision === "no_intervention"
                  ? "neutral"
                  : ruling.decision === "tribunal_intervention"
                  ? "err"
                  : "gold";

                return (
                  <div
                    key={cmp.id}
                    className="rounded-[var(--cel-r-control)] border p-3 space-y-2"
                    style={{
                      backgroundColor: "var(--cel-deck)",
                      borderColor: cmp.status === "pending" ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                    }}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          [{cmp.id}]
                        </span>
                        <div className="inline-flex items-center gap-1.5">
                          <EntityMedallion entityId={cmp.complainant_id} size="xs" />
                          <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                            {cmp.complainant_name}
                          </span>
                        </div>
                        <span className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                          vs.
                        </span>
                        <div className="inline-flex items-center gap-1.5">
                          <EntityMedallion entityId={cmp.accused_id} size="xs" />
                          <span className="text-[12.5px] font-semibold" style={{ color: "var(--cel-text-1)" }}>
                            {cmp.accused_name}
                          </span>
                        </div>
                      </div>

                      <div className="flex items-center gap-1.5 flex-wrap">
                        <StatusChip label={`Remedy: ${cmp.requested_remedy}`} tone="iris" />
                        <StatusChip
                          label={
                            ruling
                              ? ruling.decision.replace(/_/g, " ").toUpperCase()
                              : "AWAITING THRONE"
                          }
                          tone={decisionTone}
                        />
                      </div>
                    </div>

                    <p className="text-[12px]" style={{ color: "var(--cel-text-2)" }}>
                      {cmp.grievance}
                    </p>

                    {cmp.evidence && (
                      <div className="font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                        Evidence: {cmp.evidence}
                      </div>
                    )}

                    {ruling ? (
                      <div
                        className="rounded border px-2.5 py-2 text-[11.5px] flex items-start gap-2"
                        style={{
                          backgroundColor: "var(--cel-surface)",
                          borderColor: ruling.intervened ? "var(--cel-gold-line)" : "var(--cel-hairline)",
                        }}
                      >
                        <EntityMedallion entityId="heavenly_principles" size="xs" />
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-semibold" style={{ color: "var(--cel-gold)" }}>
                              Sovereign Ruling ({ruling.intervened ? "Intervened" : "Declined Intervention"})
                            </span>
                            {ruling.edict_id && (
                              <span className="font-mono text-[10px]" style={{ color: "var(--cel-text-3)" }}>
                                [{ruling.edict_id}]
                              </span>
                            )}
                          </div>
                          <p style={{ color: "var(--cel-text-2)" }}>{ruling.rationale}</p>
                        </div>
                      </div>
                    ) : (
                      <div
                        className="pt-2 border-t flex flex-wrap items-center justify-between gap-2"
                        style={{ borderColor: "var(--cel-gold-line)" }}
                      >
                        <span className="text-[11px]" style={{ color: "var(--cel-gold)" }}>
                          Decide whether Sovereign intervention is required:
                        </span>
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, undefined)}
                            className="px-2 py-1 rounded border text-[11px] font-medium"
                            style={{
                              backgroundColor: "var(--cel-gold-soft)",
                              borderColor: "var(--cel-gold-line)",
                              color: "var(--cel-gold)",
                            }}
                          >
                            Auto-Judge (HP)
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "no_intervention")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{
                              borderColor: "var(--cel-hairline)",
                              color: "var(--cel-text-2)",
                            }}
                          >
                            No Intervention
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "sovereign_warning")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{
                              backgroundColor: "var(--cel-state-warn-soft)",
                              borderColor: "var(--cel-state-warn-line)",
                              color: "var(--cel-state-warn)",
                            }}
                          >
                            Warn Accused
                          </button>
                          <button
                            type="button"
                            disabled={busyId !== null}
                            onClick={() => void handleAdjudicateComplaint(cmp.id, "tribunal_intervention")}
                            className="px-2 py-1 rounded border text-[11px]"
                            style={{
                              backgroundColor: "var(--cel-state-err-soft)",
                              borderColor: "var(--cel-state-err-line)",
                              color: "var(--cel-state-err)",
                            }}
                          >
                            Intervene &amp; Discipline
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
