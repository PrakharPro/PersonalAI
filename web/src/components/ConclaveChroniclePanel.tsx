import { useCallback, useEffect, useState } from "react";
import {
  CheckCircle2,
  Crown,
  Download,
  Loader2,
  MessageSquarePlus,
  Plus,
  RefreshCw,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { ChronicleEvent, MeetingRecord } from "../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "./EntityVisuals";

const SHADE_IDS = ["reason", "space", "time", "life", "death"] as const;

type FilterTab =
  | "all"
  | "private"
  | "supervised"
  | "audiences"
  | "rejected"
  | "interventions"
  | "chronicle";

export function ConclaveChroniclePanel() {
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const setShadeFilter = useWorkbenchStore((s) => s.setCelestiaShadeFilter);
  const selectedMeetingId = useWorkbenchStore((s) => s.selectedMeetingId);
  const setSelectedMeetingId = useWorkbenchStore((s) => s.setSelectedMeetingId);
  const trustMode = useWorkbenchStore((s) => s.runtime.trust_mode);

  const [tab, setTab] = useState<FilterTab>("all");
  const [search, setSearch] = useState("");
  const [meetings, setMeetings] = useState<MeetingRecord[]>([]);
  const [stats, setStats] = useState<Record<string, number>>({});
  const [chronicle, setChronicle] = useState<ChronicleEvent[]>([]);
  const [activeMeeting, setActiveMeeting] = useState<MeetingRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [stepInAction, setStepInAction] = useState("statement");
  const [stepInTarget, setStepInTarget] = useState("reason");
  const [stepInText, setStepInText] = useState("");
  const [stepInBusy, setStepInBusy] = useState(false);
  const [accordMsg, setAccordMsg] = useState<string | null>(null);

  const [callModal, setCallModal] = useState<{
    caller: string;
    invitees: string[];
    topic: string;
    supervised: boolean;
  } | null>(null);
  const [audModal, setAudModal] = useState<{
    targets: string[];
    purpose: string;
    agenda: string;
  } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const params: Record<string, unknown> = { limit: 60 };
      if (shadeFilter) params.shade_id = shadeFilter;
      if (search.trim()) params.search = search.trim();
      if (tab === "private") params.mode = "unsupervised_conclave";
      else if (tab === "supervised") params.mode = "supervised_conclave";
      else if (tab === "audiences") params.mode = "sovereign_audience";
      else if (tab === "rejected") params.has_rejections = true;
      else if (tab === "interventions") params.has_interventions = true;

      if (tab === "chronicle") {
        const cRes = await api.shadeChronicle({ limit: 120, shade_id: shadeFilter || undefined });
        setChronicle(cRes.events || []);
      } else {
        const mRes = await api.listShadeMeetings(params as Parameters<typeof api.listShadeMeetings>[0]);
        const list = mRes.meetings || [];
        setMeetings(list);
        setStats(mRes.stats || {});
        const pickId = selectedMeetingId && list.some((m) => m.id === selectedMeetingId)
          ? selectedMeetingId
          : list[0]?.id || "";
        if (pickId) {
          const picked = list.find((m) => m.id === pickId) || null;
          setActiveMeeting(picked);
        } else {
          setActiveMeeting(null);
        }
      }
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [tab, shadeFilter, search, selectedMeetingId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleExportMd = async (meetingId: string) => {
    const res = await api.exportShadeMeeting(meetingId);
    const blob = new Blob([res.markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = res.filename || `${meetingId}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleStepIn = async (overrideAction?: string) => {
    if (!activeMeeting || stepInBusy) return;
    setStepInBusy(true);
    setAccordMsg(null);
    try {
      const action = overrideAction || stepInAction;
      const res = await api.interveneShadeMeeting(activeMeeting.id, {
        action,
        target_shade_id: action === "approve_accord" ? undefined : stepInTarget,
        statement: stepInText.trim() || undefined,
      });
      if (res.blocked_plan_mode) {
        setAccordMsg(res.error || "Blocked in Plan (read-only) mode.");
      } else {
        setActiveMeeting(res.meeting);
        setStepInText("");
        if (action === "approve_accord") {
          setAccordMsg("Accord ratified and dispatched.");
        }
        await load();
      }
    } finally {
      setStepInBusy(false);
    }
  };

  return (
    <div className="space-y-4 text-xs">
      {/* 1. Top Filter, Search & Metrics Bar */}
      <div className="p-4 rounded-2xl border border-amber-500/25 bg-[#0b0c12] space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                { id: "all", label: "All" },
                { id: "private", label: "Private" },
                { id: "supervised", label: "Supervised" },
                { id: "audiences", label: "Sovereign Audiences" },
                { id: "rejected", label: "Rejected Invites" },
                { id: "interventions", label: "Interventions" },
                { id: "chronicle", label: "Unified Chronicle" },
              ] as const
            ).map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setTab(f.id)}
                className={`px-2.5 py-1 rounded-lg border text-[11px] font-medium transition ${
                  tab === f.id
                    ? "bg-amber-500/20 border-amber-400/50 text-amber-200"
                    : "bg-white/[0.03] border-white/10 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() =>
                setCallModal({
                  caller: "reason",
                  invitees: ["space", "time"],
                  topic: "Review current workspace invariants & open risks",
                  supervised: false,
                })
              }
              className="px-3 py-1.5 rounded-lg bg-white/10 hover:bg-white/15 border border-white/15 inline-flex items-center gap-1.5"
            >
              <MessageSquarePlus className="w-3.5 h-3.5" />
              Call Shade Conclave
            </button>
            <button
              type="button"
              onClick={() =>
                setAudModal({
                  targets: ["reason", "death"],
                  purpose: "counsel",
                  agenda: "Report live system readiness before the Throne",
                })
              }
              className="px-3 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-200 inline-flex items-center gap-1.5"
            >
              <Crown className="w-3.5 h-3.5" />
              Convene Audience
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 flex-1 min-w-[200px]">
            <div className="relative flex-1 max-w-sm">
              <Search className="w-3.5 h-3.5 absolute left-2.5 top-2 text-[var(--text-muted)]" />
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search transcripts, topics, edicts..."
                className="w-full pl-8 pr-3 py-1.5 rounded-lg bg-[#07080d] border border-white/10 outline-none focus:border-amber-400/40"
              />
            </div>
            <div className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => setShadeFilter("")}
                className={`px-2 py-1 rounded-md text-[10px] border ${
                  !shadeFilter ? "border-amber-400/50 text-amber-200 bg-amber-500/15" : "border-white/10 text-[var(--text-muted)]"
                }`}
              >
                All Shades
              </button>
              {SHADE_IDS.map((sid) => (
                <button
                  key={sid}
                  type="button"
                  onClick={() => setShadeFilter(shadeFilter === sid ? "" : sid)}
                  className={`p-1 rounded-md border ${
                    shadeFilter === sid ? "border-amber-400/60 bg-amber-500/20" : "border-white/10 opacity-75 hover:opacity-100"
                  }`}
                  title={resolveEntityVisual(sid).name}
                >
                  <EntitySigil entityId={sid} size={14} />
                </button>
              ))}
            </div>
          </div>

          <div className="flex items-center gap-3 text-[10.5px] text-[var(--text-muted)]">
            <span>Meetings: <strong className="text-[var(--text-primary)]">{stats.total_meetings ?? 0}</strong></span>
            <span>Rejections: <strong className="text-rose-300">{stats.total_rejections ?? 0}</strong></span>
            <span>Pending Accords: <strong className="text-amber-300">{stats.pending_accords ?? 0}</strong></span>
            <button
              type="button"
              onClick={() => void load()}
              className="p-1 rounded hover:bg-white/10"
              aria-label="Refresh conclaves"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>
      </div>

      {/* Unified Chronicle View */}
      {tab === "chronicle" ? (
        <div className="p-4 rounded-2xl border border-white/10 bg-[#0b0c12] space-y-2 max-h-[560px] overflow-y-auto">
          {chronicle.length === 0 ? (
            <div className="py-10 text-center text-[var(--text-muted)]">No chronicle events yet.</div>
          ) : (
            chronicle.map((ev) => (
              <div key={ev.id} className="p-3 rounded-xl bg-white/[0.03] border border-white/10 flex items-start gap-3">
                <EntitySigil entityId={ev.shade_id || "heavenly_principles"} size={16} className="mt-0.5 shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-[var(--text-primary)]">{ev.title}</span>
                    <span className="text-[10px] text-[var(--text-muted)]">{ev.kind} • {ev.ts}</span>
                  </div>
                  <p className="text-[11px] text-[var(--text-secondary)] mt-0.5">{ev.summary}</p>
                </div>
              </div>
            ))
          )}
        </div>
      ) : (
        /* Split Archive + Replay Chamber */
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          {/* Left Pane — Archive List */}
          <div className="lg:col-span-5 space-y-2 max-h-[600px] overflow-y-auto pr-1">
            {meetings.length === 0 ? (
              <div className="p-8 rounded-2xl border border-dashed border-white/15 text-center text-[var(--text-muted)]">
                No Shade conclaves match this filter yet.
              </div>
            ) : (
              meetings.map((m) => {
                const selected = activeMeeting?.id === m.id;
                const rsvpVals = Object.values(m.rsvps || {});
                const acc = rsvpVals.filter((r) => r.decision === "accepted" || r.decision === "mandatory").length;
                const rej = rsvpVals.filter((r) => r.decision === "rejected").length;
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => {
                      setActiveMeeting(m);
                      setSelectedMeetingId(m.id);
                      setAccordMsg(null);
                    }}
                    className={`w-full text-left p-3.5 rounded-xl border transition space-y-2 ${
                      selected
                        ? "bg-amber-500/10 border-amber-400/50"
                        : "bg-[#0b0c12] border-white/10 hover:border-white/25"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="px-1.5 py-0.5 rounded text-[9.5px] uppercase font-semibold bg-white/10 text-[var(--text-secondary)]">
                        {m.mode.replace(/_/g, " ")}
                      </span>
                      <span className="text-[10px] text-[var(--text-muted)]">rev {m.revision}</span>
                    </div>
                    <div className="font-semibold text-[var(--text-primary)] line-clamp-2">{m.topic}</div>
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center -space-x-1">
                        <EntityMedallion entityId={m.caller_id} size="xs" />
                        {m.invitee_ids.map((id) => (
                          <EntityMedallion key={id} entityId={id} size="xs" />
                        ))}
                      </div>
                      <div className="flex items-center gap-2 text-[10px]">
                        <span className="text-emerald-300">✓{acc}</span>
                        {rej > 0 && <span className="text-rose-300">✗{rej}</span>}
                        {m.accord && !m.accord.approved && (
                          <span className="px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 font-semibold">
                            Accord
                          </span>
                        )}
                        <span className="text-[var(--text-muted)]">{m.token_usage?.total_tokens ?? 0}t</span>
                      </div>
                    </div>
                  </button>
                );
              })
            )}
          </div>

          {/* Right Pane — Replay Chamber & Reactive Step In */}
          <div className="lg:col-span-7 rounded-2xl border border-white/10 bg-[#0b0c12] p-4 flex flex-col gap-3 min-h-[420px]">
            {!activeMeeting ? (
              <div className="flex-1 flex items-center justify-center text-[var(--text-muted)]">
                Select a meeting or launch a new Conclave / Audience.
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-start justify-between gap-2 pb-2 border-b border-white/10">
                  <div>
                    <h3 className="text-sm font-bold text-[var(--text-primary)]">{activeMeeting.topic}</h3>
                    <div className="text-[10.5px] text-[var(--text-muted)] mt-0.5">
                      {activeMeeting.id} • rev {activeMeeting.revision} • {activeMeeting.ts_start} •{" "}
                      {activeMeeting.token_usage?.total_tokens ?? 0} tokens
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => void handleExportMd(activeMeeting.id)}
                    className="px-2.5 py-1 rounded-lg bg-white/5 hover:bg-white/10 border border-white/15 inline-flex items-center gap-1"
                  >
                    <Download className="w-3.5 h-3.5" />
                    Export .md
                  </button>
                </div>

                {/* RSVP Strip */}
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(activeMeeting.rsvps || {}).map(([sid, r]) => (
                    <div
                      key={sid}
                      className={`px-2 py-1 rounded-lg border text-[10px] max-w-full ${
                        r.decision === "rejected"
                          ? "bg-rose-500/10 border-rose-500/35 text-rose-200"
                          : "bg-emerald-500/10 border-emerald-500/30 text-emerald-200"
                      }`}
                    >
                      <span className="font-semibold inline-flex items-center gap-1">
                        <EntitySigil entityId={sid} size={11} />
                        {resolveEntityVisual(sid).shortName} ({r.decision}, {r.score})
                      </span>
                      : &ldquo;{r.reply}&rdquo;
                    </div>
                  ))}
                </div>

                {/* Transcript */}
                <div className="space-y-2 max-h-[280px] overflow-y-auto pr-1">
                  {(activeMeeting.transcript || []).map((t, i) => (
                    <div key={`${t.speaker_id}-${i}`} className="flex items-start gap-2.5 p-2.5 rounded-xl bg-white/[0.03] border border-white/5">
                      <EntityMedallion entityId={t.speaker_id} size="sm" mood={t.mood_state} />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold" style={{ color: resolveEntityVisual(t.speaker_id).accent }}>
                            {resolveEntityVisual(t.speaker_id).name}
                          </span>
                          <span className="text-[9.5px] text-[var(--text-muted)]">
                            r{t.round} • {t.mood_state} • {t.tier}
                          </span>
                        </div>
                        <p className="text-[11px] text-[var(--text-secondary)] mt-0.5">{t.text}</p>
                      </div>
                    </div>
                  ))}

                  {(activeMeeting.interventions || []).map((iv, i) => (
                    <div key={`iv-${i}`} className="p-2.5 rounded-xl bg-amber-500/10 border border-amber-500/40 flex items-start gap-2">
                      <Sparkles className="w-4 h-4 text-amber-300 shrink-0 mt-0.5" />
                      <div className="text-[11px] text-amber-100">
                        <div className="font-semibold text-amber-300 uppercase text-[9.5px]">
                          Heavenly Principles Intervention ({iv.action})
                        </div>
                        {iv.edict_text || iv.statement}
                      </div>
                    </div>
                  ))}
                </div>

                {/* Conclave Accord Card */}
                {activeMeeting.accord && (
                  <div className="p-3 rounded-xl border border-amber-500/35 bg-amber-500/8 space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <div className="font-semibold text-amber-200 inline-flex items-center gap-1.5">
                        <ShieldCheck className="w-3.5 h-3.5" />
                        Conclave Accord
                      </div>
                      <span className="text-[10px] text-[var(--text-muted)]">Trust: {trustMode}</span>
                    </div>
                    <p className="text-[11px] text-[var(--text-primary)]">{activeMeeting.accord.summary}</p>
                    {activeMeeting.accord.approved ? (
                      <div className="text-[10.5px] text-emerald-300 inline-flex items-center gap-1">
                        <CheckCircle2 className="w-3.5 h-3.5" />
                        Ratified • {activeMeeting.accord.execution_result?.summary || "Executed"}
                      </div>
                    ) : (
                      <button
                        type="button"
                        disabled={stepInBusy}
                        onClick={() => void handleStepIn("approve_accord")}
                        className="px-3 py-1.5 rounded-lg bg-amber-500/25 hover:bg-amber-500/35 border border-amber-400/50 text-amber-100 font-semibold text-[11px]"
                      >
                        Approve &amp; Execute Accord
                      </button>
                    )}
                    {accordMsg && <div className="text-[10.5px] text-amber-200">{accordMsg}</div>}
                  </div>
                )}

                {/* Reactive Step In Bar */}
                <div className="pt-2 border-t border-white/10 space-y-2">
                  <div className="text-[10px] font-semibold uppercase tracking-wider text-amber-300">
                    Step In as The Heavenly Principles
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <select
                      value={stepInAction}
                      onChange={(e) => setStepInAction(e.target.value)}
                      className="px-2 py-1.5 rounded-lg bg-[#07080d] border border-white/15"
                    >
                      <option value="statement">Speak</option>
                      <option value="commend">Commend</option>
                      <option value="censure">Censure</option>
                      <option value="exile">Exile</option>
                      <option value="pardon">Pardon</option>
                    </select>
                    <select
                      value={stepInTarget}
                      onChange={(e) => setStepInTarget(e.target.value)}
                      className="px-2 py-1.5 rounded-lg bg-[#07080d] border border-white/15"
                    >
                      {SHADE_IDS.map((sid) => (
                        <option key={sid} value={sid}>
                          {resolveEntityVisual(sid).name}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      value={stepInText}
                      onChange={(e) => setStepInText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void handleStepIn();
                      }}
                      placeholder="Issue ruling or statement..."
                      className="flex-1 min-w-[160px] px-2.5 py-1.5 rounded-lg bg-[#07080d] border border-white/15"
                    />
                    <button
                      type="button"
                      disabled={stepInBusy}
                      onClick={() => void handleStepIn()}
                      className="px-3 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-200 inline-flex items-center gap-1"
                    >
                      {stepInBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
                      Step In
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* Call Conclave Modal */}
      {callModal && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="w-full max-w-md p-5 rounded-2xl bg-[#0e0f17] border border-amber-500/40 space-y-3">
            <h4 className="font-bold text-amber-300">Call Inter-Shade Conclave</h4>
            <div className="space-y-1">
              <label className="text-[10px] text-[var(--text-muted)]">Caller</label>
              <select
                value={callModal.caller}
                onChange={(e) => setCallModal({ ...callModal, caller: e.target.value })}
                className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
              >
                {SHADE_IDS.map((sid) => (
                  <option key={sid} value={sid}>{resolveEntityVisual(sid).name}</option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <label className="text-[10px] text-[var(--text-muted)]">Invitees</label>
              <div className="flex flex-wrap gap-1.5">
                {SHADE_IDS.filter((s) => s !== callModal.caller).map((sid) => {
                  const active = callModal.invitees.includes(sid);
                  return (
                    <button
                      key={sid}
                      type="button"
                      onClick={() =>
                        setCallModal({
                          ...callModal,
                          invitees: active
                            ? callModal.invitees.filter((i) => i !== sid)
                            : [...callModal.invitees, sid],
                        })
                      }
                      className={`px-2 py-1 rounded-lg border inline-flex items-center gap-1 ${
                        active ? "bg-amber-500/20 border-amber-400/50 text-amber-200" : "border-white/15 text-[var(--text-muted)]"
                      }`}
                    >
                      <EntitySigil entityId={sid} size={12} />
                      {resolveEntityVisual(sid).shortName}
                    </button>
                  );
                })}
              </div>
            </div>
            <input
              type="text"
              value={callModal.topic}
              onChange={(e) => setCallModal({ ...callModal, topic: e.target.value })}
              className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
            />
            <label className="flex items-center gap-2 text-[11px] text-[var(--text-secondary)]">
              <input
                type="checkbox"
                checked={callModal.supervised}
                onChange={(e) => setCallModal({ ...callModal, supervised: e.target.checked })}
              />
              Supervised (The Heavenly Principles presides — mandatory attendance)
            </label>
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setCallModal(null)} className="px-3 py-1.5 rounded-lg bg-white/5">
                Cancel
              </button>
              <button
                type="button"
                onClick={async () => {
                  const cm = callModal;
                  setCallModal(null);
                  const res = await api.callShadeMeeting({
                    caller_id: cm.caller,
                    invitee_ids: cm.invitees,
                    topic: cm.topic,
                    supervised: cm.supervised,
                  });
                  setSelectedMeetingId(res.meeting.id);
                  setActiveMeeting(res.meeting);
                  await load();
                }}
                className="px-3 py-1.5 rounded-lg bg-amber-500/25 border border-amber-400/50 text-amber-200 font-semibold inline-flex items-center gap-1"
              >
                <Plus className="w-3.5 h-3.5" />
                Convene
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Sovereign Audience Modal */}
      {audModal && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="w-full max-w-md p-5 rounded-2xl bg-[#0e0f17] border border-amber-500/40 space-y-3">
            <h4 className="font-bold text-amber-300">Convene Sovereign Audience</h4>
            <div className="flex flex-wrap gap-1.5">
              {SHADE_IDS.map((sid) => {
                const active = audModal.targets.includes(sid);
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() =>
                      setAudModal({
                        ...audModal,
                        targets: active
                          ? audModal.targets.filter((i) => i !== sid)
                          : [...audModal.targets, sid],
                      })
                    }
                    className={`px-2 py-1 rounded-lg border inline-flex items-center gap-1 ${
                      active ? "bg-amber-500/20 border-amber-400/50 text-amber-200" : "border-white/15 text-[var(--text-muted)]"
                    }`}
                  >
                    <EntitySigil entityId={sid} size={12} />
                    {resolveEntityVisual(sid).shortName}
                  </button>
                );
              })}
            </div>
            <select
              value={audModal.purpose}
              onChange={(e) => setAudModal({ ...audModal, purpose: e.target.value })}
              className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
            >
              <option value="counsel">Counsel</option>
              <option value="commend">Commend</option>
              <option value="discipline">Discipline</option>
              <option value="mediate">Mediate</option>
            </select>
            <input
              type="text"
              value={audModal.agenda}
              onChange={(e) => setAudModal({ ...audModal, agenda: e.target.value })}
              className="w-full px-3 py-2 rounded-lg bg-[#07080d] border border-white/15"
            />
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setAudModal(null)} className="px-3 py-1.5 rounded-lg bg-white/5">
                Cancel
              </button>
              <button
                type="button"
                onClick={async () => {
                  const am = audModal;
                  setAudModal(null);
                  const res = await api.conveneSovereignAudience({
                    target_shade_ids: am.targets,
                    purpose: am.purpose,
                    agenda: am.agenda,
                  });
                  setSelectedMeetingId(res.meeting.id);
                  setActiveMeeting(res.meeting);
                  await load();
                }}
                className="px-3 py-1.5 rounded-lg bg-amber-500/25 border border-amber-400/50 text-amber-200 font-semibold"
              >
                Summon Shades
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
