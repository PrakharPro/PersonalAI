import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Crown,
  Download,
  Filter,
  Loader2,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Scale,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
  User,
  X,
  XCircle,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { ChronicleEvent, MeetingIntervention, MeetingRecord, MeetingTurn } from "../types";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "./EntityVisuals";
import { MarkdownRenderer } from "./MarkdownRenderer";

const SHADE_IDS = ["reason", "space", "time", "life", "death"] as const;

const SHADE_DEFAULT_AUTHORITIES: Record<string, string[]> = {
  reason: ["tree_of_thought", "cognitive_council", "deep_research", "goal_decomposition", "smart_routing"],
  space: ["workspace_exec", "browser_gui", "app_studio", "remote_bridge", "project_builds"],
  time: ["memory_recall", "rag_index", "time_travel_checkpoints", "foresight", "missions_scheduler"],
  life: ["tool_forge", "prompt_evolution", "skill_synthesis", "team_spawn", "rsi_self_mod"],
  death: ["red_team_arena", "immune_healing", "sentinel_rollback", "compute_governor", "process_termination"],
};

const NON_DEFAULT_STANCES: Record<string, { label: string; cls: string }> = {
  negotiate: { label: "Negotiating", cls: "bg-amber-500/15 border-amber-400/35 text-amber-300" },
  reluctant: { label: "Reluctant", cls: "bg-orange-500/15 border-orange-400/35 text-orange-300" },
  refuse: { label: "Refused", cls: "bg-rose-500/15 border-rose-400/40 text-rose-300" },
  rebel: { label: "Rebelled", cls: "bg-red-500/20 border-red-400/50 text-red-200 font-semibold" },
  appeal: { label: "Appealing", cls: "bg-violet-500/15 border-violet-400/40 text-violet-300" },
  sovereign: { label: "Sovereign", cls: "bg-amber-500/20 border-amber-400/50 text-amber-200 font-semibold" },
};

type ViewTab = "all" | "conclaves" | "sovereign" | "chronicle";
type ConveneMode = "private" | "supervised" | "audience";

type StreamEntry =
  | { kind: "turn"; ts: string; seq: number; data: MeetingTurn }
  | { kind: "intervention"; ts: string; seq: number; data: MeetingIntervention };

function modeLabel(m: MeetingRecord): { label: string; dotCls: string } {
  if (m.mode === "sovereign_audience") return { label: "Audience", dotCls: "bg-amber-400" };
  if (m.mode === "council_of_shades") return { label: "Council", dotCls: "bg-yellow-300" };
  if (m.mode === "supervised_conclave") return { label: "Supervised", dotCls: "bg-sky-400" };
  if (String(m.trigger || "").startsWith("auto:")) return { label: "Auto Private", dotCls: "bg-violet-400" };
  return { label: "Private", dotCls: "bg-emerald-400" };
}

function accordPill(m: MeetingRecord): { label: string; cls: string } | null {
  const acc = m.accord;
  if (!acc) return null;
  if (acc.approval_status === "vetoed") {
    return { label: "Vetoed", cls: "bg-rose-500/15 text-rose-300 border-rose-400/30" };
  }
  if (acc.approved) {
    const by = acc.approved_by || acc.approver_id || "heavenly_principles";
    const byName = by === "heavenly_principles" ? "Throne" : resolveEntityVisual(by).shortName;
    return { label: by === "heavenly_principles" ? "Ratified · Throne" : `Approved · ${byName}`, cls: "bg-emerald-500/15 text-emerald-300 border-emerald-400/30" };
  }
  const owner = acc.approval_authority === "initiator_shade" ? resolveEntityVisual(m.caller_id).shortName : "Throne";
  return { label: `Pending · ${owner}`, cls: "bg-amber-500/15 text-amber-200 border-amber-400/30" };
}

export function ConclaveChroniclePanel() {
  const shadeFilter = useWorkbenchStore((s) => s.celestiaShadeFilter);
  const setShadeFilter = useWorkbenchStore((s) => s.setCelestiaShadeFilter);
  const selectedMeetingId = useWorkbenchStore((s) => s.selectedMeetingId);
  const setSelectedMeetingId = useWorkbenchStore((s) => s.setSelectedMeetingId);
  const celestiaVersion = useWorkbenchStore((s) => s.celestiaVersion);

  const [tab, setTab] = useState<ViewTab>("all");
  const [search, setSearch] = useState("");
  const [onlyRejected, setOnlyRejected] = useState(false);
  const [onlyInterventions, setOnlyInterventions] = useState(false);
  const [showFilters, setShowFilters] = useState(false);
  const [showRsvps, setShowRsvps] = useState(false);
  const [showOverflow, setShowOverflow] = useState(false);
  const [showReceipt, setShowReceipt] = useState(false);
  const [autonomyLive, setAutonomyLive] = useState<boolean | null>(null);

  const [meetings, setMeetings] = useState<MeetingRecord[]>([]);
  const [chronicle, setChronicle] = useState<ChronicleEvent[]>([]);
  const [activeMeeting, setActiveMeeting] = useState<MeetingRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [conveningLabel, setConveningLabel] = useState<string | null>(null);

  // Composer state
  const [userTarget, setUserTarget] = useState("");
  const [userMessage, setUserMessage] = useState("");
  const [busyAction, setBusyAction] = useState(false);
  const [accordMsg, setAccordMsg] = useState<string | null>(null);

  // Unified Convene Modal
  const [conveneOpen, setConveneOpen] = useState(false);
  const [conveneMode, setConveneMode] = useState<ConveneMode>("private");
  const [conveneCaller, setConveneCaller] = useState<string>("reason");
  const [conveneInvitees, setConveneInvitees] = useState<string[]>(["space", "time"]);
  const [conveneTopic, setConveneTopic] = useState("");
  const [conveneAutoApprove, setConveneAutoApprove] = useState(true);
  const [conveneShowOpts, setConveneShowOpts] = useState(false);
  const [conveneRounds, setConveneRounds] = useState(2);
  const [convenePurpose, setConvenePurpose] = useState("counsel");

  // On-demand Admin Tribunal Override modal
  const [showAdminModal, setShowAdminModal] = useState(false);
  const [adminAction, setAdminAction] = useState("statement");
  const [adminTarget, setAdminTarget] = useState("reason");
  const [adminAuthority, setAdminAuthority] = useState("tree_of_thought");
  const [adminTransferTo, setAdminTransferTo] = useState("heavenly_principles");
  const [adminText, setAdminText] = useState("");

  const overflowRef = useRef<HTMLDivElement>(null);
  const filterRef = useRef<HTMLDivElement>(null);
  const rsvpRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (overflowRef.current && !overflowRef.current.contains(e.target as Node)) setShowOverflow(false);
      if (filterRef.current && !filterRef.current.contains(e.target as Node)) setShowFilters(false);
      if (rsvpRef.current && !rsvpRef.current.contains(e.target as Node)) setShowRsvps(false);
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      void api.celestiaAutonomyStatus().then((r) => setAutonomyLive(Boolean(r.status?.enabled))).catch(() => {});
      if (tab === "chronicle") {
        const cRes = await api.shadeChronicle({ limit: 120, shade_id: shadeFilter || undefined });
        setChronicle(cRes.events || []);
      } else {
        const params: Parameters<typeof api.listShadeMeetings>[0] = { limit: 60 };
        if (shadeFilter) params.shade_id = shadeFilter;
        if (search.trim()) params.search = search.trim();
        if (onlyRejected) params.has_rejections = true;
        if (onlyInterventions) params.has_interventions = true;
        if (tab === "conclaves") params.mode = "unsupervised_conclave";
        const mRes = await api.listShadeMeetings(params);
        let list = mRes.meetings || [];
        if (tab === "sovereign") {
          list = list.filter((m) => m.mode !== "unsupervised_conclave");
        }
        setMeetings(list);
        const pickId =
          selectedMeetingId && list.some((m) => m.id === selectedMeetingId)
            ? selectedMeetingId
            : list[0]?.id || "";
        setActiveMeeting(pickId ? list.find((m) => m.id === pickId) || null : null);
      }
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [tab, shadeFilter, search, onlyRejected, onlyInterventions, selectedMeetingId]);

  useEffect(() => {
    void load();
  }, [load, celestiaVersion]);

  const handleExportMd = async (meetingId: string) => {
    const res = await api.exportShadeMeeting(meetingId);
    const blob = new Blob([res.markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = res.filename || `${meetingId}.md`;
    a.click();
    URL.revokeObjectURL(url);
    setShowOverflow(false);
  };

  const handleChamberAction = async (opts: {
    action: string;
    actor: string;
    target_shade_id?: string;
    authority?: string;
    transfer_to?: string;
    statement?: string;
  }) => {
    if (!activeMeeting || busyAction) return;
    setBusyAction(true);
    setAccordMsg(null);
    try {
      const res = await api.interveneShadeMeeting(activeMeeting.id, opts);
      if (res.blocked_plan_mode || res.ok === false) {
        setAccordMsg(res.error || "Action blocked.");
      } else {
        setActiveMeeting(res.meeting);
        if (opts.action === "user_message") setUserMessage("");
        if (opts.action === "approve_accord" || opts.action === "auto_review_accord") {
          setAccordMsg(res.rationale || `Accord ${res.decision || "ratified"}.`);
        }
        if (opts.action === "veto_accord") setAccordMsg("Accord vetoed.");
        if (opts.action === "hp_arbitrate") setAccordMsg("The Heavenly Principles ruled.");
        await load();
      }
    } finally {
      setBusyAction(false);
    }
  };

  const handleConveneSubmit = async () => {
    const cleanTopic = conveneTopic.trim() || "Align on active workspace priorities & risks";
    const targets = conveneInvitees.filter((s) => conveneMode === "audience" || s !== conveneCaller);
    if (targets.length === 0) return;
    setConveneOpen(false);
    setConveningLabel(
      conveneMode === "audience"
        ? `Convening Sovereign Audience...`
        : `Convening ${conveneMode === "private" ? "private" : "supervised"} Conclave...`
    );
    try {
      const res =
        conveneMode === "audience"
          ? await api.conveneSovereignAudience({
              target_shade_ids: targets,
              purpose: convenePurpose,
              agenda: cleanTopic,
              auto_approve: conveneAutoApprove,
            })
          : await api.callShadeMeeting({
              caller_id: conveneCaller,
              invitee_ids: targets,
              topic: cleanTopic,
              supervised: conveneMode === "supervised",
              max_rounds: conveneRounds,
              auto_approve: conveneAutoApprove,
            });
      setSelectedMeetingId(res.meeting.id);
      setActiveMeeting(res.meeting);
      setConveneTopic("");
      setAccordMsg(null);
      await load();
    } finally {
      setConveningLabel(null);
    }
  };

  const chronologicalStream = useMemo<StreamEntry[]>(() => {
    if (!activeMeeting) return [];
    const items: StreamEntry[] = [];
    (activeMeeting.transcript || []).forEach((t, i) => {
      items.push({ kind: "turn", ts: t.ts || "", seq: i, data: t });
    });
    (activeMeeting.interventions || []).forEach((iv, i) => {
      items.push({ kind: "intervention", ts: iv.ts || "", seq: 1000 + i, data: iv });
    });
    items.sort((a, b) => {
      if (a.ts && b.ts && a.ts !== b.ts) return a.ts.localeCompare(b.ts);
      return a.seq - b.seq;
    });
    return items;
  }, [activeMeeting]);

  const activeFiltersCount = (shadeFilter ? 1 : 0) + (onlyRejected ? 1 : 0) + (onlyInterventions ? 1 : 0);

  const activeRsvps = activeMeeting ? Object.entries(activeMeeting.rsvps || {}) : [];
  const rejectedRsvpCount = activeRsvps.filter(([, r]) => r.decision === "rejected").length;

  const isPrivateMeeting = activeMeeting?.mode === "unsupervised_conclave";
  const accordApproverId =
    activeMeeting?.accord?.approval_authority === "initiator_shade"
      ? activeMeeting.caller_id
      : "heavenly_principles";
  const accordApproverLabel =
    accordApproverId === "heavenly_principles" ? "Throne" : resolveEntityVisual(accordApproverId).shortName;

  return (
    <div className="flex flex-col gap-3 text-xs">
      {/* Live in-flight indicator */}
      {conveningLabel && (
        <div
          role="status"
          className="px-3.5 py-2 rounded-xl border border-amber-400/40 bg-amber-500/10 flex items-center gap-2 text-amber-200 font-medium"
        >
          <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
          <span>{conveningLabel}</span>
        </div>
      )}

      {/* Minimal Single-Row Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-1">
        <div className="inline-flex items-center gap-0.5 p-0.5 rounded-xl bg-white/[0.04] border border-white/10">
          {(
            [
              { id: "all", label: "All" },
              { id: "conclaves", label: "Conclaves" },
              { id: "sovereign", label: "Sovereign" },
              { id: "chronicle", label: "Chronicle" },
            ] as const
          ).map((f) => (
            <button
              key={f.id}
              type="button"
              onClick={() => setTab(f.id)}
              className={`px-3 py-1.5 rounded-lg text-[11px] font-medium transition ${
                tab === f.id
                  ? "bg-amber-500/20 text-amber-200 shadow-sm ring-1 ring-amber-400/35"
                  : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
            >
              {f.label}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2 flex-1 justify-end min-w-[240px]">
          <div className="relative flex-1 max-w-[220px]">
            <Search className="w-3.5 h-3.5 absolute left-2.5 top-2 text-[var(--text-muted)]" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search..."
              className="w-full pl-8 pr-2.5 py-1.5 rounded-xl bg-white/[0.04] border border-white/10 outline-none focus:border-amber-400/40 text-[11px]"
            />
          </div>

          <div ref={filterRef} className="relative">
            <button
              type="button"
              onClick={() => setShowFilters((v) => !v)}
              className={`px-2.5 py-1.5 rounded-xl border inline-flex items-center gap-1.5 text-[11px] transition ${
                activeFiltersCount > 0
                  ? "bg-amber-500/15 border-amber-400/40 text-amber-200"
                  : "bg-white/[0.04] border-white/10 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              }`}
              aria-label="Filter meetings"
            >
              <Filter className="w-3.5 h-3.5" />
              {activeFiltersCount > 0 && (
                <span className="w-4 h-4 rounded-full bg-amber-400 text-[#090a0f] text-[9.5px] font-bold inline-flex items-center justify-center">
                  {activeFiltersCount}
                </span>
              )}
            </button>
            {showFilters && (
              <div className="absolute right-0 mt-1.5 w-60 p-3 rounded-2xl bg-[#10121a] border border-white/15 shadow-2xl z-30 space-y-3">
                <div className="space-y-1.5">
                  <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Shade</div>
                  <div className="flex flex-wrap gap-1">
                    <button
                      type="button"
                      onClick={() => setShadeFilter("")}
                      className={`px-2 py-1 rounded-lg text-[10px] border ${
                        !shadeFilter ? "border-amber-400/50 bg-amber-500/15 text-amber-200" : "border-white/10 text-[var(--text-muted)]"
                      }`}
                    >
                      All
                    </button>
                    {SHADE_IDS.map((sid) => (
                      <button
                        key={sid}
                        type="button"
                        onClick={() => setShadeFilter(shadeFilter === sid ? "" : sid)}
                        className={`p-1 rounded-lg border ${
                          shadeFilter === sid ? "border-amber-400/60 bg-amber-500/20" : "border-white/10 opacity-75 hover:opacity-100"
                        }`}
                        title={resolveEntityVisual(sid).name}
                      >
                        <EntitySigil entityId={sid} size={14} />
                      </button>
                    ))}
                  </div>
                </div>
                <div className="space-y-1.5 pt-2 border-t border-white/10">
                  <label className="flex items-center gap-2 text-[11px] text-[var(--text-secondary)] cursor-pointer">
                    <input type="checkbox" checked={onlyRejected} onChange={(e) => setOnlyRejected(e.target.checked)} />
                    Rejected invites only
                  </label>
                  <label className="flex items-center gap-2 text-[11px] text-[var(--text-secondary)] cursor-pointer">
                    <input type="checkbox" checked={onlyInterventions} onChange={(e) => setOnlyInterventions(e.target.checked)} />
                    With rulings / inputs
                  </label>
                </div>
              </div>
            )}
          </div>

          {autonomyLive !== null && (
            <span
              className="hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl bg-white/[0.03] border border-white/10 text-[10.5px] text-[var(--text-muted)]"
              title="Autonomous private conclaves & Sovereign oversight"
            >
              <span className={`w-1.5 h-1.5 rounded-full ${autonomyLive ? "bg-emerald-400 animate-pulse" : "bg-zinc-500"}`} />
              {autonomyLive ? "Auto" : "Paused"}
            </span>
          )}

          <button
            type="button"
            onClick={() => void load()}
            className="p-1.5 rounded-xl bg-white/[0.04] border border-white/10 hover:bg-white/10 text-[var(--text-secondary)]"
            aria-label="Refresh conclaves"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>

          <button
            type="button"
            onClick={() => setConveneOpen(true)}
            className="px-3.5 py-1.5 rounded-xl bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/50 text-amber-100 font-semibold inline-flex items-center gap-1.5 transition"
          >
            <Plus className="w-3.5 h-3.5" />
            Convene
          </button>
        </div>
      </div>

      {/* Unified Chronicle Tab */}
      {tab === "chronicle" ? (
        <div className="rounded-2xl border border-white/10 bg-[#0b0c12] p-4 space-y-2 max-h-[66vh] overflow-y-auto">
          {chronicle.length === 0 ? (
            <div className="py-14 text-center text-[var(--text-muted)]">No chronicle events yet.</div>
          ) : (
            chronicle.map((ev) => (
              <div key={ev.id} className="px-3 py-2.5 rounded-xl hover:bg-white/[0.03] border border-transparent hover:border-white/10 flex items-start gap-3 transition">
                <EntitySigil entityId={ev.shade_id || "heavenly_principles"} size={15} className="mt-0.5 shrink-0" />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-[var(--text-primary)] truncate">{ev.title}</span>
                    <span className="text-[10px] text-[var(--text-muted)] shrink-0">{ev.kind}</span>
                  </div>
                  <p className="text-[11px] text-[var(--text-secondary)] mt-0.5 line-clamp-2">{ev.summary}</p>
                </div>
              </div>
            ))
          )}
        </div>
      ) : (
        /* Decluttered 2-Pane Split Layout (4:8) */
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 min-h-[560px]">
          {/* Left Archive Rail */}
          <div className="lg:col-span-4 rounded-2xl border border-white/10 bg-[#0b0c12] p-2 space-y-1 max-h-[68vh] overflow-y-auto">
            {meetings.length === 0 ? (
              <div className="py-14 px-4 text-center text-[var(--text-muted)]">
                No sessions match. Click <strong className="text-amber-300">+ Convene</strong> to start one.
              </div>
            ) : (
              meetings.map((m) => {
                const selected = activeMeeting?.id === m.id;
                const ml = modeLabel(m);
                const pill = accordPill(m);
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => {
                      setActiveMeeting(m);
                      setSelectedMeetingId(m.id);
                      setAccordMsg(null);
                      setShowRsvps(false);
                      setShowReceipt(false);
                    }}
                    className={`w-full text-left px-3 py-2.5 rounded-xl border transition space-y-2 ${
                      selected
                        ? "bg-amber-500/10 border-amber-400/40"
                        : "bg-transparent border-transparent hover:bg-white/[0.03] hover:border-white/10"
                    }`}
                  >
                    <div className="flex items-center gap-2">
                      <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${ml.dotCls}`} />
                      <span className="text-[10px] text-[var(--text-muted)]">{ml.label}</span>
                      {pill && (
                        <span className={`ml-auto px-1.5 py-0.5 rounded-full border text-[9px] font-medium ${pill.cls}`}>
                          {pill.label}
                        </span>
                      )}
                    </div>
                    <div className="font-medium text-[var(--text-primary)] line-clamp-1 text-[11.5px]">
                      {m.topic}
                    </div>
                    <div className="flex items-center -space-x-1.5">
                      <EntityMedallion entityId={m.caller_id} size="xs" />
                      {m.invitee_ids.slice(0, 4).map((id) => (
                        <EntityMedallion key={id} entityId={id} size="xs" />
                      ))}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          {/* Right Modern Chamber */}
          <div className="lg:col-span-8 rounded-2xl border border-white/10 bg-[#0b0c12] flex flex-col overflow-hidden max-h-[68vh]">
            {!activeMeeting ? (
              <div className="flex-1 flex flex-col items-center justify-center gap-2 text-[var(--text-muted)] py-20">
                <Crown className="w-6 h-6 text-amber-400/40" />
                <span>Select a session or click <strong className="text-amber-300">+ Convene</strong></span>
              </div>
            ) : (
              <>
                {/* Slim Chamber Header */}
                <div className="px-4 py-3 border-b border-white/10 flex items-center justify-between gap-3 shrink-0">
                  <div className="min-w-0 flex-1">
                    <h3 className="text-[13px] font-semibold text-[var(--text-primary)] truncate">
                      {activeMeeting.topic}
                    </h3>
                    <div className="flex items-center gap-2 mt-0.5 text-[10px] text-[var(--text-muted)]">
                      <span className="inline-flex items-center gap-1">
                        <span className={`w-1.5 h-1.5 rounded-full ${modeLabel(activeMeeting).dotCls}`} />
                        {modeLabel(activeMeeting).label}
                      </span>
                      <span>·</span>
                      <span>
                        Approval: <strong className="text-[var(--text-secondary)]">{accordApproverLabel}</strong>
                      </span>
                    </div>
                  </div>

                  <div className="flex items-center gap-2 shrink-0">
                    {/* Participant Stack -> RSVP Popover */}
                    <div ref={rsvpRef} className="relative">
                      <button
                        type="button"
                        onClick={() => setShowRsvps((v) => !v)}
                        className="flex items-center -space-x-1.5 px-1.5 py-1 rounded-xl hover:bg-white/5 transition"
                        title="View participant RSVPs"
                      >
                        <EntityMedallion entityId={activeMeeting.caller_id} size="xs" />
                        {activeMeeting.invitee_ids.map((id) => (
                          <EntityMedallion key={id} entityId={id} size="xs" />
                        ))}
                        {rejectedRsvpCount > 0 && (
                          <span className="ml-2 pl-1.5 text-[9.5px] font-semibold text-rose-300">
                            -{rejectedRsvpCount}
                          </span>
                        )}
                      </button>
                      {showRsvps && (
                        <div className="absolute right-0 mt-1.5 w-72 p-3 rounded-2xl bg-[#10121a] border border-white/15 shadow-2xl z-30 space-y-2">
                          <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                            Participant RSVPs
                          </div>
                          {activeRsvps.length === 0 ? (
                            <div className="text-[11px] text-[var(--text-muted)]">No invitees recorded.</div>
                          ) : (
                            activeRsvps.map(([sid, r]) => (
                              <div key={sid} className="flex items-start gap-2 text-[10.5px]">
                                <EntitySigil entityId={sid} size={13} className="mt-0.5 shrink-0" />
                                <div className="min-w-0">
                                  <span className={r.decision === "rejected" ? "text-rose-300 font-semibold" : "text-emerald-300 font-semibold"}>
                                    {resolveEntityVisual(sid).shortName} · {r.decision}
                                  </span>
                                  <p className="text-[var(--text-muted)] leading-snug">&ldquo;{r.reply}&rdquo;</p>
                                </div>
                              </div>
                            ))
                          )}
                        </div>
                      )}
                    </div>

                    {/* Overflow Menu */}
                    <div ref={overflowRef} className="relative">
                      <button
                        type="button"
                        onClick={() => setShowOverflow((v) => !v)}
                        className="p-1.5 rounded-xl hover:bg-white/10 text-[var(--text-secondary)]"
                        aria-label="Meeting options"
                      >
                        <MoreHorizontal className="w-4 h-4" />
                      </button>
                      {showOverflow && (
                        <div className="absolute right-0 mt-1.5 w-48 p-1.5 rounded-xl bg-[#10121a] border border-white/15 shadow-2xl z-30 space-y-0.5">
                          <button
                            type="button"
                            onClick={() => void handleExportMd(activeMeeting.id)}
                            className="w-full px-2.5 py-2 rounded-lg hover:bg-white/10 flex items-center gap-2 text-[11px] text-[var(--text-primary)]"
                          >
                            <Download className="w-3.5 h-3.5" />
                            Export Markdown
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setShowOverflow(false);
                              setShowAdminModal(true);
                            }}
                            className="w-full px-2.5 py-2 rounded-lg hover:bg-rose-500/15 flex items-center gap-2 text-[11px] text-rose-200"
                          >
                            <Scale className="w-3.5 h-3.5" />
                            Admin Tribunal Override
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                </div>

                {/* Unified Chronological Chat Stream */}
                <div className="flex-1 overflow-y-auto px-4 py-3 space-y-3 min-h-[260px]">
                  {chronologicalStream.map((entry, idx) => {
                    if (entry.kind === "intervention") {
                      const iv = entry.data;
                      const isUser = iv.actor === "user" || iv.action === "user_message";
                      const isShade = SHADE_IDS.includes(iv.actor as (typeof SHADE_IDS)[number]);
                      return (
                        <div
                          key={`iv-${idx}`}
                          className={`mx-2 px-3 py-2 rounded-xl border flex items-start gap-2.5 ${
                            isUser
                              ? "bg-sky-500/8 border-sky-400/30"
                              : isShade
                              ? "bg-emerald-500/8 border-emerald-400/30"
                              : "bg-amber-500/8 border-amber-400/30"
                          }`}
                        >
                          {isUser ? (
                            <User className="w-3.5 h-3.5 text-sky-300 shrink-0 mt-0.5" />
                          ) : isShade ? (
                            <EntitySigil entityId={iv.actor} size={14} className="mt-0.5 shrink-0" />
                          ) : (
                            <Sparkles className="w-3.5 h-3.5 text-amber-300 shrink-0 mt-0.5" />
                          )}
                          <div className="text-[11px] text-[var(--text-primary)] min-w-0">
                            <span
                              className={`text-[9.5px] uppercase font-semibold mr-1.5 ${
                                isUser ? "text-sky-300" : isShade ? "text-emerald-300" : "text-amber-300"
                              }`}
                            >
                              {isUser
                                ? "You"
                                : isShade
                                ? `${resolveEntityVisual(iv.actor).shortName} (${iv.action.replace(/_/g, " ")})`
                                : `Throne (${iv.action.replace(/_/g, " ")})`}
                            </span>
                            <span className="text-[var(--text-secondary)]">{iv.edict_text || iv.statement}</span>
                          </div>
                        </div>
                      );
                    }
                    const t = entry.data;
                    const vis = resolveEntityVisual(t.speaker_id);
                    const stanceBadge = t.stance ? NON_DEFAULT_STANCES[String(t.stance).toLowerCase()] : undefined;
                    return (
                      <div key={`t-${idx}`} className="flex items-start gap-3">
                        <EntityMedallion entityId={t.speaker_id} size="sm" mood={t.mood_state} />
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex items-center gap-2">
                            <span className="font-semibold text-[11.5px]" style={{ color: vis.accent }}>
                              {vis.name}
                            </span>
                            {stanceBadge && (
                              <span className={`px-1.5 py-[1px] rounded-full border text-[9px] uppercase ${stanceBadge.cls}`}>
                                {stanceBadge.label}
                              </span>
                            )}
                          </div>
                          <div className="text-[11.5px] text-[var(--text-secondary)] leading-relaxed">
                            <MarkdownRenderer content={t.text} />
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>

                {/* Governance-Aware Inline Accord Footer */}
                {activeMeeting.accord && (
                  <div className="mx-3 mb-2 px-3.5 py-2.5 rounded-xl border border-amber-500/30 bg-amber-500/[0.06] space-y-1.5 shrink-0">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 text-[11px] font-semibold text-amber-200">
                        <ShieldCheck className="w-3.5 h-3.5 shrink-0" />
                        <span className="truncate max-w-[360px]">{activeMeeting.accord.summary}</span>
                      </div>

                      {activeMeeting.accord.approval_status === "vetoed" ? (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-rose-500/15 border border-rose-400/35 text-rose-200 text-[10px] font-medium">
                          <XCircle className="w-3 h-3" />
                          Vetoed by {activeMeeting.accord.approved_by === "heavenly_principles" ? "Throne" : resolveEntityVisual(activeMeeting.accord.approved_by || "").shortName}
                        </span>
                      ) : activeMeeting.accord.approved ? (
                        <button
                          type="button"
                          onClick={() => setShowReceipt((v) => !v)}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/15 border border-emerald-400/35 text-emerald-200 text-[10px] font-medium"
                        >
                          <CheckCircle2 className="w-3 h-3" />
                          {activeMeeting.accord.approved_by === "heavenly_principles"
                            ? "Ratified by Throne"
                            : `Approved by ${resolveEntityVisual(activeMeeting.accord.approved_by || activeMeeting.caller_id).shortName}`}
                          {showReceipt ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                        </button>
                      ) : (
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={busyAction}
                            onClick={() =>
                              void handleChamberAction({
                                action: "auto_review_accord",
                                actor: isPrivateMeeting ? activeMeeting.caller_id : "heavenly_principles",
                              })
                            }
                            className="px-2.5 py-1 rounded-lg bg-amber-500/25 hover:bg-amber-500/35 border border-amber-400/50 text-amber-100 font-semibold text-[10.5px] disabled:opacity-40"
                          >
                            Let {accordApproverLabel} Decide
                          </button>
                          <button
                            type="button"
                            disabled={busyAction}
                            onClick={() =>
                              void handleChamberAction({
                                action: "veto_accord",
                                actor: isPrivateMeeting ? activeMeeting.caller_id : "heavenly_principles",
                              })
                            }
                            className="px-2 py-1 rounded-lg bg-white/5 hover:bg-rose-500/20 border border-white/15 hover:border-rose-400/40 text-[var(--text-secondary)] hover:text-rose-200 text-[10.5px] disabled:opacity-40"
                          >
                            Veto
                          </button>
                        </div>
                      )}
                    </div>

                    {Array.isArray(activeMeeting.accord.steps) && activeMeeting.accord.steps.length > 1 && (
                      <div className="flex flex-wrap gap-1.5">
                        {activeMeeting.accord.steps.map((st, idx) => (
                          <span
                            key={idx}
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-white/[0.04] border border-white/10 text-[10px] text-[var(--text-secondary)]"
                            title={st.task}
                          >
                            <EntitySigil entityId={st.shade_id} size={10} />
                            {resolveEntityVisual(st.shade_id).shortName}: {st.task.slice(0, 42)}
                          </span>
                        ))}
                      </div>
                    )}

                    {showReceipt && activeMeeting.accord.execution_result && (
                      <div className="text-[10.5px] text-[var(--text-muted)] pt-1 border-t border-white/10">
                        {activeMeeting.accord.execution_result.summary || "Executed."}
                      </div>
                    )}
                    {accordMsg && <div className="text-[10.5px] text-amber-200">{accordMsg}</div>}
                  </div>
                )}

                {/* Minimal Floating Bottom Composer */}
                <div className="px-3 pb-3 pt-1 shrink-0">
                  <div className="flex items-center gap-1.5 px-2 py-1.5 rounded-2xl bg-[#07080d] border border-white/15 focus-within:border-amber-400/50 transition">
                    <select
                      aria-label="Target Shade"
                      value={userTarget}
                      onChange={(e) => setUserTarget(e.target.value)}
                      className="px-2 py-1 rounded-lg bg-white/[0.04] border border-white/10 text-[10.5px] text-[var(--text-secondary)] outline-none"
                    >
                      <option value="">All</option>
                      {SHADE_IDS.map((sid) => (
                        <option key={sid} value={sid}>
                          {resolveEntityVisual(sid).shortName}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      value={userMessage}
                      onChange={(e) => setUserMessage(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && userMessage.trim()) {
                          void handleChamberAction({
                            action: "user_message",
                            actor: "user",
                            target_shade_id: userTarget || undefined,
                            statement: userMessage.trim(),
                          });
                        }
                      }}
                      placeholder="Address the chamber..."
                      className="flex-1 bg-transparent outline-none text-[11.5px] px-1.5"
                    />
                    <button
                      type="button"
                      disabled={busyAction}
                      onClick={() =>
                        void handleChamberAction({
                          action: "hp_arbitrate",
                          actor: "heavenly_principles",
                          target_shade_id: userTarget || undefined,
                          statement: userMessage.trim() || undefined,
                        })
                      }
                      title="Ask The Heavenly Principles to Arbitrate"
                      className="px-2 py-1 rounded-xl bg-amber-500/15 hover:bg-amber-500/25 border border-amber-400/40 text-amber-200 inline-flex items-center gap-1 text-[10.5px] disabled:opacity-40"
                    >
                      <Scale className="w-3 h-3" />
                      <span className="hidden sm:inline">Arbitrate</span>
                    </button>
                    <button
                      type="button"
                      disabled={busyAction || !userMessage.trim()}
                      onClick={() =>
                        void handleChamberAction({
                          action: "user_message",
                          actor: "user",
                          target_shade_id: userTarget || undefined,
                          statement: userMessage.trim(),
                        })
                      }
                      className="p-1.5 rounded-xl bg-sky-500/25 hover:bg-sky-500/35 border border-sky-400/50 text-sky-100 disabled:opacity-35"
                      aria-label="Send message to chamber"
                    >
                      {busyAction ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* Unified Modern Convene Modal */}
      {conveneOpen && (
        <div className="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="w-full max-w-lg rounded-2xl bg-[#0e1018] border border-amber-500/35 p-5 space-y-4 shadow-2xl">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 font-semibold text-sm text-amber-200">
                <Crown className="w-4 h-4" />
                Convene Session
              </div>
              <button
                type="button"
                onClick={() => setConveneOpen(false)}
                className="p-1 rounded-lg hover:bg-white/10 text-[var(--text-muted)]"
                aria-label="Close convene modal"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {/* Mode Switcher */}
            <div className="grid grid-cols-3 gap-1.5 p-1 rounded-xl bg-black/40 border border-white/10">
              {(
                [
                  { id: "private", label: "Private", sub: "Initiator approves" },
                  { id: "supervised", label: "Supervised", sub: "Throne approves" },
                  { id: "audience", label: "Audience", sub: "Mandatory summons" },
                ] as const
              ).map((m) => (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => setConveneMode(m.id)}
                  className={`px-2 py-2 rounded-lg text-center transition ${
                    conveneMode === m.id
                      ? "bg-amber-500/20 border border-amber-400/50 text-amber-100"
                      : "border border-transparent text-[var(--text-secondary)] hover:bg-white/5"
                  }`}
                >
                  <div className="font-semibold text-[11px]">{m.label}</div>
                  <div className="text-[9.5px] opacity-75">{m.sub}</div>
                </button>
              ))}
            </div>

            {/* Caller Selection (non-audience) */}
            {conveneMode !== "audience" && (
              <div className="space-y-1.5">
                <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">Initiator Shade</div>
                <div className="flex flex-wrap gap-1.5">
                  {SHADE_IDS.map((sid) => {
                    const active = conveneCaller === sid;
                    return (
                      <button
                        key={sid}
                        type="button"
                        onClick={() => {
                          setConveneCaller(sid);
                          setConveneInvitees((prev) => prev.filter((p) => p !== sid));
                        }}
                        className={`px-2.5 py-1 rounded-xl border inline-flex items-center gap-1.5 text-[11px] transition ${
                          active ? "bg-amber-500/20 border-amber-400/50 text-amber-100" : "border-white/10 text-[var(--text-muted)] hover:border-white/25"
                        }`}
                      >
                        <EntitySigil entityId={sid} size={12} />
                        {resolveEntityVisual(sid).shortName}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Invitees / Summoned Targets */}
            <div className="space-y-1.5">
              <div className="text-[10px] uppercase tracking-wider text-[var(--text-muted)]">
                {conveneMode === "audience" ? "Summon Shades" : "Invite Peers"}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {SHADE_IDS.filter((s) => conveneMode === "audience" || s !== conveneCaller).map((sid) => {
                  const active = conveneInvitees.includes(sid);
                  return (
                    <button
                      key={sid}
                      type="button"
                      onClick={() =>
                        setConveneInvitees((prev) =>
                          active ? prev.filter((i) => i !== sid) : [...prev, sid]
                        )
                      }
                      className={`px-2.5 py-1 rounded-xl border inline-flex items-center gap-1.5 text-[11px] transition ${
                        active ? "bg-emerald-500/15 border-emerald-400/45 text-emerald-200" : "border-white/10 text-[var(--text-muted)] hover:border-white/25"
                      }`}
                    >
                      <EntitySigil entityId={sid} size={12} />
                      {resolveEntityVisual(sid).shortName}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Topic */}
            <textarea
              rows={2}
              value={conveneTopic}
              onChange={(e) => setConveneTopic(e.target.value)}
              placeholder={
                conveneMode === "audience"
                  ? "Agenda before The Heavenly Principles..."
                  : "Topic for the Shades to deliberate..."
              }
              className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15 focus:border-amber-400/50 outline-none text-[11.5px] resize-none"
            />

            {/* Auto-Approve Governance Toggle */}
            <label className="flex items-start gap-2.5 p-2.5 rounded-xl bg-white/[0.03] border border-white/10 cursor-pointer">
              <input
                type="checkbox"
                checked={conveneAutoApprove}
                onChange={(e) => setConveneAutoApprove(e.target.checked)}
                className="mt-0.5"
              />
              <div className="space-y-0.5">
                <div className="text-[11px] font-medium text-[var(--text-primary)]">
                  Autonomous Accord Approval
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  {conveneMode === "private"
                    ? `${resolveEntityVisual(conveneCaller).name} will review & self-approve the private accord.`
                    : "The Heavenly Principles will autonomously review, approve, or veto the directive."}
                </div>
              </div>
            </label>

            {/* Collapsible Optional Settings */}
            <div>
              <button
                type="button"
                onClick={() => setConveneShowOpts((v) => !v)}
                className="text-[10.5px] text-[var(--text-muted)] hover:text-[var(--text-secondary)] inline-flex items-center gap-1"
              >
                {conveneShowOpts ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                Options
              </button>
              {conveneShowOpts && (
                <div className="mt-2 flex items-center gap-3">
                  {conveneMode === "audience" ? (
                    <select
                      aria-label="Audience purpose"
                      value={convenePurpose}
                      onChange={(e) => setConvenePurpose(e.target.value)}
                      className="px-2.5 py-1.5 rounded-lg bg-[#07080d] border border-white/15 text-[11px]"
                    >
                      <option value="counsel">Counsel</option>
                      <option value="commend">Commend</option>
                      <option value="discipline">Discipline</option>
                      <option value="mediate">Mediate</option>
                    </select>
                  ) : (
                    <label className="inline-flex items-center gap-2 text-[11px] text-[var(--text-secondary)]">
                      Rounds
                      <select
                        value={conveneRounds}
                        onChange={(e) => setConveneRounds(Number(e.target.value))}
                        className="px-2 py-1 rounded-lg bg-[#07080d] border border-white/15"
                      >
                        <option value={1}>1</option>
                        <option value={2}>2</option>
                        <option value={3}>3</option>
                      </select>
                    </label>
                  )}
                </div>
              )}
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setConveneOpen(false)}
                className="px-3.5 py-1.5 rounded-xl bg-white/5 hover:bg-white/10 text-[11px]"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={conveneInvitees.filter((s) => conveneMode === "audience" || s !== conveneCaller).length === 0}
                onClick={() => void handleConveneSubmit()}
                className="px-4 py-1.5 rounded-xl bg-amber-500/25 hover:bg-amber-500/35 border border-amber-400/50 text-amber-100 font-semibold text-[11px] inline-flex items-center gap-1.5 disabled:opacity-40"
              >
                <Plus className="w-3.5 h-3.5" />
                {conveneMode === "audience" ? "Summon Shades" : "Convene"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* On-Demand Admin Tribunal Override Modal */}
      {showAdminModal && activeMeeting && (
        <div className="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="w-full max-w-md rounded-2xl bg-[#0e1018] border border-rose-500/35 p-5 space-y-3 shadow-2xl">
            <div className="flex items-center justify-between">
              <h4 className="font-semibold text-rose-200 text-sm">Admin Tribunal Override</h4>
              <button
                type="button"
                onClick={() => setShowAdminModal(false)}
                className="p-1 rounded-lg hover:bg-white/10 text-[var(--text-muted)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <select
              aria-label="Override action"
              value={adminAction}
              onChange={(e) => setAdminAction(e.target.value)}
              className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15"
            >
              <option value="statement">Speak as Throne</option>
              <option value="commend">Commend</option>
              <option value="censure">Censure</option>
              <option value="strip">Strip / Transfer Authority</option>
              <option value="grant">Grant Authority</option>
              <option value="exile">Exile</option>
              <option value="pardon">Pardon</option>
            </select>
            <select
              aria-label="Override target Shade"
              value={adminTarget}
              onChange={(e) => {
                const next = e.target.value;
                setAdminTarget(next);
                setAdminAuthority(SHADE_DEFAULT_AUTHORITIES[next]?.[0] || "tree_of_thought");
              }}
              className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15"
            >
              {SHADE_IDS.map((sid) => (
                <option key={sid} value={sid}>{resolveEntityVisual(sid).name}</option>
              ))}
            </select>
            {(adminAction === "strip" || adminAction === "grant") && (
              <select
                aria-label="Override authority"
                value={adminAuthority}
                onChange={(e) => setAdminAuthority(e.target.value)}
                className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15"
              >
                {Object.values(SHADE_DEFAULT_AUTHORITIES).flat().map((a) => (
                  <option key={a} value={a}>{a}</option>
                ))}
              </select>
            )}
            {adminAction === "strip" && (
              <select
                aria-label="Transfer authority to"
                value={adminTransferTo}
                onChange={(e) => setAdminTransferTo(e.target.value)}
                className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15"
              >
                <option value="heavenly_principles">Hold at Throne</option>
                {SHADE_IDS.filter((s) => s !== adminTarget).map((sid) => (
                  <option key={sid} value={sid}>→ {resolveEntityVisual(sid).shortName}</option>
                ))}
              </select>
            )}
            <input
              type="text"
              value={adminText}
              onChange={(e) => setAdminText(e.target.value)}
              placeholder="Override statement / reason..."
              className="w-full px-3 py-2 rounded-xl bg-[#07080d] border border-white/15"
            />
            <div className="flex justify-end gap-2 pt-1">
              <button type="button" onClick={() => setShowAdminModal(false)} className="px-3 py-1.5 rounded-xl bg-white/5">
                Cancel
              </button>
              <button
                type="button"
                disabled={busyAction}
                onClick={async () => {
                  await handleChamberAction({
                    action: adminAction,
                    actor: "heavenly_principles",
                    target_shade_id: adminTarget,
                    authority: adminAction === "strip" || adminAction === "grant" ? adminAuthority : undefined,
                    transfer_to: adminAction === "strip" ? adminTransferTo : undefined,
                    statement: adminText.trim() || undefined,
                  });
                  setAdminText("");
                  setShowAdminModal(false);
                }}
                className="px-3.5 py-1.5 rounded-xl bg-rose-500/25 border border-rose-400/50 text-rose-100 font-semibold"
              >
                Apply
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
