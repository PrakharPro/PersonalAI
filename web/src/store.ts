import { create } from "zustand";
import { api, type CancelRunResponse } from "./api";
import type {
  ActivityStatus,
  AgentTodoItem,
  ApprovalRequestPayload,
  AttachmentMeta,
  AutomationItem,
  ChatMessage,
  CompanionRuntimeState,
  InspectorTab,
  McpPreset,
  McpServerInfo,
  MergeQueueState,
  NavSection,
  ProjectRunInfo,
  ProviderCatalogEntry,
  RsiBacklogItem,
  RsiCampaignInfo,
  RsiRunInfo,
  RunTimelineAnchor,
  ShellJobInfo,
  SkillItem,
  StreamingTurn,
  SubagentInfo,
  ThemeId,
  ThreadArtifact,
  ThreadSummary,
  ToolTrace,
  TrustMode,
  WorkerJobInfo,
} from "./types";

const DEFAULT_RUNTIME: CompanionRuntimeState = {
  mood: "chill",
  personality: "normal",
  outfit: "casual",
  trust_mode: "full_auto",
  dnd_mode: false,
  compact_overlay_mode: false,
  privacy_mode: false,
  snark_locked: false,
  active_thread_id: "default",
  active_workspace_path: "",
};

export function isSubagentActive(s: SubagentInfo): boolean {
  const st = String(s.status || "").toLowerCase();
  return st === "running" || st === "queued";
}

export function isProjectRunActive(r: ProjectRunInfo): boolean {
  const st = String(r.status || "").toLowerCase();
  return st === "running" || st === "queued" || st === "planning" || st === "starting";
}

export function isShellJobActive(j: ShellJobInfo): boolean {
  return String(j.status || "").toLowerCase() === "running";
}

export function isWorkerJobActive(j: WorkerJobInfo): boolean {
  const st = String(j.status || "").toLowerCase();
  return st === "queued" || st === "running" || st === "requeued";
}

export function isRsiRunActive(r: RsiRunInfo): boolean {
  const st = String(r.status || "").toLowerCase();
  return (
    st === "queued" ||
    st === "diagnosing" ||
    st === "planning" ||
    st === "building" ||
    st === "verifying" ||
    st === "queued_for_merge" ||
    st === "merging" ||
    st === "running"
  );
}

export function countActiveRuns(state: {
  subagents: SubagentInfo[];
  projectRuns: ProjectRunInfo[];
  shellJobs: ShellJobInfo[];
  workerJobs: WorkerJobInfo[];
  rsiRuns: RsiRunInfo[];
}): number {
  return (
    state.subagents.filter(isSubagentActive).length +
    state.projectRuns.filter(isProjectRunActive).length +
    state.shellJobs.filter(isShellJobActive).length +
    state.workerJobs.filter(isWorkerJobActive).length +
    state.rsiRuns.filter(isRsiRunActive).length
  );
}

function normalizeMessage(raw: unknown, fallbackThreadId = "default"): ChatMessage {
  const m = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const content = String(m.content ?? m.text ?? "");
  let createdAt = m.created_at ? String(m.created_at) : undefined;
  if (!createdAt && typeof m.ts === "number" && Number.isFinite(m.ts)) {
    createdAt = new Date(m.ts * 1000).toISOString();
  }
  const roleRaw = String(m.role || "assistant").toLowerCase();
  const role: ChatMessage["role"] =
    roleRaw === "user" ? "user" : roleRaw === "system" ? "system" : "assistant";
  return {
    id: m.id !== undefined && m.id !== null ? (m.id as number | string) : undefined,
    thread_id: String(m.thread_id || fallbackThreadId),
    stream_id: m.stream_id ? String(m.stream_id) : undefined,
    role,
    content,
    text: m.text !== undefined ? String(m.text) : content,
    pose: m.pose !== undefined ? (m.pose as string | null) : undefined,
    mood: m.mood !== undefined ? (m.mood as string | null) : undefined,
    subvocal: m.subvocal ? String(m.subvocal) : undefined,
    source: m.source ? String(m.source) : undefined,
    provider: m.provider ? String(m.provider) : undefined,
    model: m.model ? String(m.model) : undefined,
    used_vision: Boolean(m.used_vision),
    cancelled: Boolean(m.cancelled),
    tool_traces: Array.isArray(m.tool_traces) ? (m.tool_traces as ToolTrace[]) : undefined,
    attachments: Array.isArray(m.attachments) ? (m.attachments as AttachmentMeta[]) : undefined,
    created_at: createdAt,
    ts: (m.ts as string | number | undefined) ?? undefined,
  };
}

function isTempId(id: unknown): boolean {
  if (typeof id !== "string") return false;
  return id.startsWith("local_") || id.startsWith("asst_") || id.startsWith("msg_");
}

function parseTimestampMs(raw?: string | number): number | null {
  if (raw === undefined || raw === null || raw === "") return null;
  if (typeof raw === "number") {
    if (!Number.isFinite(raw)) return null;
    return raw < 1e12 ? raw * 1000 : raw;
  }
  const s = String(raw).trim();
  if (!s) return null;
  if (/^\d+(?:\.\d+)?$/.test(s)) {
    const n = Number(s);
    if (!Number.isFinite(n)) return null;
    return n < 1e12 ? n * 1000 : n;
  }
  const ms = Date.parse(s);
  return Number.isNaN(ms) ? null : ms;
}

function mergeMessage(base: ChatMessage, incoming: ChatMessage): ChatMessage {
  const preferIncomingId =
    incoming.id !== undefined && incoming.id !== null && !isTempId(incoming.id);
  const baseTraces = base.tool_traces || [];
  const incTraces = incoming.tool_traces || [];
  const baseAtts = base.attachments || [];
  const incAtts = incoming.attachments || [];

  return {
    ...base,
    ...incoming,
    id: preferIncomingId ? incoming.id : base.id ?? incoming.id,
    stream_id: incoming.stream_id || base.stream_id,
    subvocal: incoming.subvocal || base.subvocal,
    mood: incoming.mood || base.mood,
    provider: incoming.provider || base.provider,
    model: incoming.model || base.model,
    created_at:
      (typeof base.created_at === "string" && base.created_at.includes("T")
        ? base.created_at
        : incoming.created_at) ||
      incoming.created_at ||
      base.created_at,
    tool_traces: incTraces.length >= baseTraces.length ? incTraces : baseTraces,
    attachments: incAtts.length >= baseAtts.length ? incAtts : baseAtts,
    status: incoming.status || base.status,
    error: incoming.error || base.error,
  };
}

function dedupeMessages(
  existing: ChatMessage[],
  incoming: ChatMessage[],
  mode: "append" | "history" = "append"
): ChatMessage[] {
  const result: ChatMessage[] = [...existing];

  const insertChronologically = (msg: ChatMessage, msgMs: number | null) => {
    if (mode !== "history" || msgMs === null || result.length === 0) {
      result.push(msg);
      return;
    }
    let lastTsMs: number | null = null;
    for (let i = result.length - 1; i >= 0; i -= 1) {
      const rMs = parseTimestampMs(result[i].created_at ?? result[i].ts);
      if (rMs !== null) {
        lastTsMs = rMs;
        break;
      }
    }
    if (lastTsMs === null || msgMs >= lastTsMs) {
      result.push(msg);
      return;
    }
    let insertIdx = 0;
    for (let i = result.length - 1; i >= 0; i -= 1) {
      const rMs = parseTimestampMs(result[i].created_at ?? result[i].ts);
      if (rMs !== null && rMs <= msgMs) {
        insertIdx = i + 1;
        break;
      }
    }
    result.splice(insertIdx, 0, msg);
  };

  for (const msg of incoming) {
    const content = msg.content || msg.text || "";
    const idStr =
      msg.id !== undefined && msg.id !== null && !isTempId(msg.id) ? String(msg.id) : "";
    const msgMs = parseTimestampMs(msg.created_at ?? msg.ts);

    // 1. Exact non-temp ID match (same role & content)
    if (idStr) {
      const idIdx = result.findIndex((r) => {
        const rId = r.id !== undefined && r.id !== null && !isTempId(r.id) ? String(r.id) : "";
        return rId === idStr && r.role === msg.role && (r.content || r.text || "") === content;
      });
      if (idIdx >= 0) {
        result[idIdx] = mergeMessage(result[idIdx], msg);
        continue;
      }
    }

    // 2. Exact stream_id match
    if (msg.stream_id) {
      const streamIdx = result.findIndex(
        (r) => r.role === msg.role && r.stream_id && r.stream_id === msg.stream_id
      );
      if (streamIdx >= 0) {
        result[streamIdx] = mergeMessage(result[streamIdx], msg);
        continue;
      }
    }

    // 3. Content + ID/time match (best timestamp proximity, ties broken to latest index)
    const msgIsTemp = isTempId(msg.id);
    let bestIdx = -1;
    let bestDiff = Number.POSITIVE_INFINITY;

    for (let i = result.length - 1; i >= 0; i -= 1) {
      const r = result[i];
      if (r.role !== msg.role || (r.content || r.text || "") !== content) continue;
      const rIsTemp = isTempId(r.id);
      const rMs = parseTimestampMs(r.created_at ?? r.ts);

      if (rIsTemp !== msgIsTemp) {
        // Temp <-> Persisted pair (optimistic local_ / asst_ / msg_ matched to DB row)
        if (msgMs === null || rMs === null) {
          if (bestIdx === -1) {
            bestIdx = i;
            bestDiff = 0;
          }
          continue;
        }
        const diff = Math.abs(msgMs - rMs);
        if (diff <= 30_000 && diff < bestDiff) {
          bestIdx = i;
          bestDiff = diff;
        }
      } else if (!rIsTemp && !msgIsTemp) {
        // Persisted <-> Persisted pair ("default" reload: thread_messages ISO vs chat_messages float ts)
        if (msgMs === null || rMs === null) continue;
        const diff = Math.abs(msgMs - rMs);
        if (diff <= 2000 && diff < bestDiff) {
          bestIdx = i;
          bestDiff = diff;
        }
      }
    }

    if (bestIdx >= 0) {
      result[bestIdx] = mergeMessage(result[bestIdx], msg);
      continue;
    }

    insertChronologically(msg, msgMs);
  }

  return result;
}

function normalizeApproval(raw: unknown, fallbackThreadId = "default"): ApprovalRequestPayload | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const approvalId = String(obj.approval_id || "").trim();
  if (!approvalId) return null;
  const toolName = String(obj.tool_name || "tool").trim();
  const rawDetails = Array.isArray(obj.details) ? obj.details : [];
  const details = rawDetails
    .filter((d): d is Record<string, unknown> => Boolean(d && typeof d === "object"))
    .map((d) => ({ label: String(d.label || ""), value: String(d.value || "") }))
    .filter((d) => d.label && d.value);

  if (details.length === 0 && obj.arguments_preview) {
    details.push({ label: "Arguments", value: String(obj.arguments_preview) });
  }

  let expiresIn = Number(obj.expires_in_s);
  if (!Number.isFinite(expiresIn) || expiresIn <= 0) {
    if (typeof obj.expires_at === "number" && Number.isFinite(obj.expires_at)) {
      expiresIn = Math.max(1, obj.expires_at - Date.now() / 1000);
    } else {
      expiresIn = 90;
    }
  }

  return {
    approval_id: approvalId,
    tool_name: toolName,
    title: String(obj.title || `Approve ${toolName}`),
    summary: String(obj.summary || obj.arguments_preview || `Approve execution of ${toolName}`),
    details,
    risk: String(obj.risk || "medium").toLowerCase(),
    expires_in_s: expiresIn,
    thread_id: String(obj.thread_id || fallbackThreadId),
    ts: typeof obj.ts === "number" ? obj.ts : Date.now() / 1000,
    received_at_ms: Date.now(),
    status: "pending",
  };
}

function sortThreads(threads: ThreadSummary[]): ThreadSummary[] {
  return [...threads].sort((a, b) => {
    const pinDiff = Number(Boolean(b.pinned)) - Number(Boolean(a.pinned));
    if (pinDiff !== 0) return pinDiff;
    return String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
  });
}

function anchorRunToThread(
  map: Record<string, RunTimelineAnchor[]>,
  threadId: string | undefined,
  runId: string,
  messageCount: number
): Record<string, RunTimelineAnchor[]> {
  if (!threadId || !runId) return map;
  const existing = map[threadId] || [];
  if (existing.some((a) => a.runId === runId)) return map;
  const next: RunTimelineAnchor = {
    runId,
    afterMessageCount: Math.max(0, messageCount),
    linkedAtMs: Date.now(),
  };
  return { ...map, [threadId]: [...existing, next].slice(-30) };
}

function undismissRun(
  map: Record<string, string[]>,
  threadId: string | undefined,
  runId: string
): Record<string, string[]> {
  if (!threadId || !runId) return map;
  const existing = map[threadId];
  if (!existing || !existing.includes(runId)) return map;
  return { ...map, [threadId]: existing.filter((id) => id !== runId) };
}

interface WorkbenchStore {
  ready: boolean;
  wsConnected: boolean;
  wsUrl: string;
  theme: ThemeId;
  nav: NavSection;
  railCollapsed: boolean;
  mobileRailOpen: boolean;
  inspectorOpen: boolean;
  inspectorTab: InspectorTab;
  showSubvocal: boolean;

  runtime: CompanionRuntimeState;
  personaSettings: Record<string, unknown>;
  models: ProviderCatalogEntry[];
  selectedProvider: string;
  selectedModel: string;
  selectedEffort: string;

  threads: ThreadSummary[];
  messagesByThread: Record<string, ChatMessage[]>;
  artifactsByThread: Record<string, ThreadArtifact[]>;
  streamingByThread: Record<string, StreamingTurn | null>;
  statusByThread: Record<string, string>;
  liveTracesByThread: Record<string, ToolTrace[]>;
  approvalsByThread: Record<string, ApprovalRequestPayload | null>;
  settledApprovalsByThread: Record<string, ApprovalRequestPayload[]>;
  chatRunAnchorsByThread: Record<string, RunTimelineAnchor[]>;
  dismissedRunIdsByThread: Record<string, string[]>;

  // Active-thread mirrored slices for convenience
  messages: ChatMessage[];
  artifacts: ThreadArtifact[];
  activeArtifact: ThreadArtifact | null;
  liveTraces: ToolTrace[];
  pendingApproval: ApprovalRequestPayload | null;
  streamingId: string | null;
  streamingText: string;
  statusText: string;

  voiceState: { state: string; level: number; live_mode: boolean };
  activityStatus: ActivityStatus | null;

  subagents: SubagentInfo[];
  projectRuns: ProjectRunInfo[];
  shellJobs: ShellJobInfo[];
  workerJobs: WorkerJobInfo[];
  rsiRuns: RsiRunInfo[];
  rsiCampaigns: RsiCampaignInfo[];
  rsiBacklog: RsiBacklogItem[];
  mergeQueue: MergeQueueState;
  todosByThread: Record<string, AgentTodoItem[]>;
  automations: AutomationItem[];
  skills: SkillItem[];
  mcpServers: McpServerInfo[];
  mcpPresets: McpPreset[];

  bootstrap: () => Promise<void>;
  setWsConnected: (connected: boolean) => void;
  setTheme: (theme: ThemeId) => void;
  setNav: (nav: NavSection) => void;
  toggleRail: () => void;
  setMobileRailOpen: (open: boolean) => void;
  setInspector: (open: boolean, tab?: InspectorTab) => void;
  openArtifact: (art: ThreadArtifact) => void;
  toggleSubvocal: () => void;
  setModelSelection: (provider: string, model: string) => void;
  setEffortSelection: (effort: string) => void;

  selectThread: (threadId: string) => Promise<void>;
  createThread: (title?: string, workspacePath?: string) => Promise<void>;
  renameThread: (threadId: string, title: string) => Promise<void>;
  togglePinThread: (threadId: string) => Promise<void>;
  setThreadWorkspace: (threadId: string, workspacePath: string) => Promise<void>;
  deleteThread: (threadId: string) => Promise<void>;
  clearThread: (threadId?: string) => Promise<void>;
  setTrustMode: (mode: TrustMode) => Promise<void>;
  setDndMode: (enabled: boolean) => Promise<void>;
  setOverlayCompact: (compact: boolean) => Promise<void>;
  sendMessage: (payload: {
    text: string;
    include_vision?: boolean;
    attachments?: AttachmentMeta[];
    context_refs?: string[];
  }) => Promise<void>;
  cancelChat: (threadId?: string) => Promise<void>;
  respondApproval: (decision: "approve" | "deny", threadId?: string) => Promise<void>;
  cancelRun: (runId: string) => Promise<CancelRunResponse>;
  dismissRun: (runId: string, threadId?: string) => void;
  dismissRuns: (runIds: string[], threadId?: string) => void;
  refreshRuns: () => Promise<void>;
  refreshAutomationsAndSkills: () => Promise<void>;
  refreshMcp: () => Promise<void>;
  handleWsMessage: (msg: Record<string, unknown>) => void;
}

function withSyncedActive<T extends WorkbenchStore>(next: T): T {
  const tid = next.runtime.active_thread_id || "default";
  const stream = next.streamingByThread[tid] || null;
  return {
    ...next,
    messages: next.messagesByThread[tid] || [],
    artifacts: next.artifactsByThread[tid] || [],
    liveTraces: next.liveTracesByThread[tid] || [],
    pendingApproval: next.approvalsByThread[tid] || null,
    streamingId: stream?.streamId || null,
    streamingText: stream?.text || "",
    statusText: next.statusByThread[tid] || "",
  };
}

export const useWorkbenchStore = create<WorkbenchStore>((set, get) => ({
  ready: false,
  wsConnected: false,
  wsUrl: "ws://127.0.0.1:8765",
  theme: (localStorage.getItem("kiri_theme") as ThemeId) || "obsidian",
  nav: "chat",
  railCollapsed: false,
  mobileRailOpen: false,
  inspectorOpen: false,
  inspectorTab: "artifacts",
  showSubvocal: false,

  runtime: DEFAULT_RUNTIME,
  personaSettings: {},
  models: [],
  selectedProvider: "",
  selectedModel: "",
  selectedEffort: "auto",

  threads: [],
  messagesByThread: { default: [] },
  artifactsByThread: { default: [] },
  streamingByThread: {},
  statusByThread: {},
  liveTracesByThread: {},
  approvalsByThread: {},
  settledApprovalsByThread: {},
  chatRunAnchorsByThread: {},
  dismissedRunIdsByThread: {},

  messages: [],
  artifacts: [],
  activeArtifact: null,
  liveTraces: [],
  pendingApproval: null,
  streamingId: null,
  streamingText: "",
  statusText: "",

  voiceState: { state: "idle", level: 0, live_mode: false },
  activityStatus: null,

  subagents: [],
  projectRuns: [],
  shellJobs: [],
  workerJobs: [],
  rsiRuns: [],
  rsiCampaigns: [],
  rsiBacklog: [],
  mergeQueue: {
    queued_run_ids: [],
    merging_run_id: null,
    merged_run_ids: [],
    pending_restart: false,
  },
  todosByThread: {},
  automations: [],
  skills: [],
  mcpServers: [],
  mcpPresets: [],

  bootstrap: async () => {
    try {
      const data = await api.bootstrap();
      const theme =
        (localStorage.getItem("kiri_theme") as ThemeId) || (data.theme as ThemeId) || "obsidian";
      document.documentElement.setAttribute("data-theme", theme);
      const st = (data.state || DEFAULT_RUNTIME) as CompanionRuntimeState;
      const activeTid = st.active_thread_id || "default";

      const rawMsgs = Array.isArray(data.messages) ? data.messages : [];
      const normMsgs = rawMsgs.map((m) => normalizeMessage(m, activeTid));

      const rawArts = Array.isArray(data.artifacts) ? (data.artifacts as ThreadArtifact[]) : [];

      const runsObj =
        data.runs && typeof data.runs === "object"
          ? (data.runs as Record<string, unknown>)
          : {};
      const subagents = (runsObj.subagents as SubagentInfo[]) || (data.subagents as SubagentInfo[]) || [];
      const projectRuns = (runsObj.project_runs as ProjectRunInfo[]) || [];
      const shellJobs = (runsObj.shell_jobs as ShellJobInfo[]) || [];
      const workerJobs = (runsObj.worker_jobs as WorkerJobInfo[]) || [];
      const rsiRuns = (runsObj.rsi_runs as RsiRunInfo[]) || [];
      const rsiCampaigns =
        (runsObj.rsi_campaigns as RsiCampaignInfo[]) ||
        (data.rsi_campaigns as RsiCampaignInfo[]) ||
        [];
      const rsiBacklog =
        (runsObj.rsi_backlog as RsiBacklogItem[]) ||
        (data.rsi_backlog as RsiBacklogItem[]) ||
        [];
      const mergeQueue =
        (runsObj.merge_queue as MergeQueueState) ||
        (data.merge_queue as MergeQueueState) || {
          queued_run_ids: [],
          merging_run_id: null,
          merged_run_ids: [],
          pending_restart: false,
        };

      const rawApprovals = Array.isArray(data.active_approvals)
        ? data.active_approvals
        : data.active_approval
        ? [data.active_approval]
        : [];

      set((prev) => {
        const mergedActiveMsgs = dedupeMessages(
          normMsgs,
          prev.messagesByThread[activeTid] || [],
          "history"
        );
        const msgCountFor = (tid: string) =>
          tid === activeTid ? mergedActiveMsgs.length : (prev.messagesByThread[tid] || []).length;

        const nextApprovals: Record<string, ApprovalRequestPayload | null> = {
          ...prev.approvalsByThread,
        };
        for (const item of rawApprovals) {
          const card = normalizeApproval(item, activeTid);
          if (card) {
            const cardTid = card.thread_id || activeTid;
            nextApprovals[cardTid] = {
              ...card,
              after_message_count: msgCountFor(cardTid),
            };
          }
        }

        // Only anchor currently ACTIVE runs on bootstrap (historical finished runs stay in RunsView / Inspector)
        let anchors = { ...prev.chatRunAnchorsByThread };
        for (const s of subagents) {
          if (s.thread_id && isSubagentActive(s)) {
            anchors = anchorRunToThread(anchors, s.thread_id, s.id, msgCountFor(s.thread_id));
          }
        }
        for (const p of projectRuns) {
          const pid = p.run_id ?? p.id;
          if (p.thread_id && pid !== undefined && isProjectRunActive(p)) {
            anchors = anchorRunToThread(anchors, p.thread_id, `proj:${pid}`, msgCountFor(p.thread_id));
          }
        }
        for (const sh of shellJobs) {
          if (sh.thread_id && sh.task_id && isShellJobActive(sh)) {
            anchors = anchorRunToThread(anchors, sh.thread_id, `shell:${sh.task_id}`, msgCountFor(sh.thread_id));
          }
        }
        for (const w of workerJobs) {
          const wid = w.job_id ?? w.id;
          if (w.thread_id && wid !== undefined && isWorkerJobActive(w)) {
            anchors = anchorRunToThread(anchors, w.thread_id, `job:${wid}`, msgCountFor(w.thread_id));
          }
        }
        for (const r of rsiRuns) {
          const rid = r.run_id ?? r.id;
          if (r.thread_id && rid !== undefined && isRsiRunActive(r)) {
            anchors = anchorRunToThread(anchors, r.thread_id, `rsi:${rid}`, msgCountFor(r.thread_id));
          }
        }

        return withSyncedActive({
          ...prev,
          ready: true,
          wsUrl: String(data.ws_url || "ws://127.0.0.1:8765"),
          theme,
          runtime: { ...DEFAULT_RUNTIME, ...st, active_thread_id: activeTid },
          voiceState: (data.voice_state as { state: string; level: number; live_mode: boolean }) || {
            state: "idle",
            level: 0,
            live_mode: false,
          },
          personaSettings: (data.persona_settings as Record<string, unknown>) || {},
          models: (data.models as ProviderCatalogEntry[]) || [],
          threads: sortThreads((data.threads as ThreadSummary[]) || []),
          messagesByThread: {
            ...prev.messagesByThread,
            [activeTid]: mergedActiveMsgs,
          },
          artifactsByThread: {
            ...prev.artifactsByThread,
            [activeTid]: rawArts,
          },
          approvalsByThread: nextApprovals,
          chatRunAnchorsByThread: anchors,
          subagents,
          projectRuns,
          shellJobs,
          workerJobs,
          rsiRuns,
          rsiCampaigns,
          rsiBacklog,
          mergeQueue,
          automations: (data.automations as AutomationItem[]) || [],
          skills: (data.skills as SkillItem[]) || [],
        });
      });
    } catch {
      set({ ready: true });
    }
  },

  setWsConnected: (connected) => set({ wsConnected: connected }),

  setTheme: (theme) => {
    localStorage.setItem("kiri_theme", theme);
    document.documentElement.setAttribute("data-theme", theme);
    set({ theme });
  },

  setNav: (nav) => {
    set({ nav, mobileRailOpen: false });
    if (nav === "runs") {
      void get().refreshRuns();
    }
  },

  toggleRail: () => set((s) => ({ railCollapsed: !s.railCollapsed })),
  setMobileRailOpen: (open) => set({ mobileRailOpen: open }),

  setInspector: (open, tab) => {
    const nextTab = tab || get().inspectorTab;
    set({ inspectorOpen: open, inspectorTab: nextTab });
    if (open && nextTab === "runs") {
      void get().refreshRuns();
    }
  },

  openArtifact: (art) => set({ activeArtifact: art, inspectorOpen: true, inspectorTab: "artifacts" }),
  toggleSubvocal: () => set((s) => ({ showSubvocal: !s.showSubvocal })),
  setModelSelection: (provider, model) => set({ selectedProvider: provider, selectedModel: model }),
  setEffortSelection: (effort) => set({ selectedEffort: effort }),

  selectThread: async (threadId) => {
    const target = get().threads.find((t) => t.id === threadId);
    // Switch immediately to existing cached messages/streaming state for snappy UX
    set((s) =>
      withSyncedActive({
        ...s,
        runtime: {
          ...s.runtime,
          active_thread_id: threadId,
          active_workspace_path: target?.workspace_path ?? s.runtime.active_workspace_path,
        },
        nav: "chat",
        mobileRailOpen: false,
      })
    );
    try {
      const [mRes, aRes] = await Promise.all([
        api.threadMessages(threadId),
        api.threadArtifacts(threadId),
      ]);
      const normMsgs = ((mRes.messages as unknown[]) || []).map((m) => normalizeMessage(m, threadId));
      const arts = (aRes.artifacts as ThreadArtifact[]) || [];
      set((s) =>
        withSyncedActive({
          ...s,
          messagesByThread: {
            ...s.messagesByThread,
            [threadId]: dedupeMessages(
              s.streamingByThread[threadId] ? s.messagesByThread[threadId] || [] : [],
              normMsgs
            ),
          },
          artifactsByThread: {
            ...s.artifactsByThread,
            [threadId]: arts,
          },
        })
      );
    } catch {
      // keep cached view
    }
  },

  createThread: async (title = "New Chat", workspacePath = "") => {
    const res = await api.createThread({
      title,
      workspace_path: workspacePath || get().runtime.active_workspace_path,
      trust_mode: get().runtime.trust_mode,
    });
    const listRes = await api.listThreads();
    const tid = res.thread.id;
    set((s) =>
      withSyncedActive({
        ...s,
        threads: sortThreads(listRes.threads || s.threads),
        runtime: {
          ...s.runtime,
          active_thread_id: tid,
          active_workspace_path: res.thread.workspace_path || s.runtime.active_workspace_path,
        },
        messagesByThread: { ...s.messagesByThread, [tid]: [] },
        artifactsByThread: { ...s.artifactsByThread, [tid]: [] },
        nav: "chat",
        mobileRailOpen: false,
      })
    );
  },

  renameThread: async (threadId, title) => {
    const clean = title.trim();
    if (!clean) return;
    const res = await api.updateThread(threadId, { title: clean });
    set((s) => ({
      threads: sortThreads(
        s.threads.map((t) => (t.id === threadId ? { ...t, ...res.thread, title: clean } : t))
      ),
    }));
  },

  togglePinThread: async (threadId) => {
    const target = get().threads.find((t) => t.id === threadId);
    if (!target) return;
    const nextPinned = !target.pinned;
    const res = await api.updateThread(threadId, { pinned: nextPinned });
    set((s) => ({
      threads: sortThreads(
        s.threads.map((t) => (t.id === threadId ? { ...t, ...res.thread, pinned: nextPinned } : t))
      ),
    }));
  },

  setThreadWorkspace: async (threadId, workspacePath) => {
    const clean = workspacePath.trim();
    const res = await api.updateThread(threadId, { workspace_path: clean });
    set((s) => ({
      threads: sortThreads(
        s.threads.map((t) =>
          t.id === threadId ? { ...t, ...res.thread, workspace_path: clean } : t
        )
      ),
      runtime:
        s.runtime.active_thread_id === threadId
          ? { ...s.runtime, active_workspace_path: clean }
          : s.runtime,
    }));
  },

  deleteThread: async (threadId) => {
    await api.deleteThread(threadId);
    const listRes = await api.listThreads();
    set((s) => {
      const nextMsgs = { ...s.messagesByThread };
      const nextArts = { ...s.artifactsByThread };
      const nextStreaming = { ...s.streamingByThread };
      const nextStatus = { ...s.statusByThread };
      const nextTraces = { ...s.liveTracesByThread };
      const nextApprovals = { ...s.approvalsByThread };
      const nextSettled = { ...s.settledApprovalsByThread };
      const nextAnchors = { ...s.chatRunAnchorsByThread };
      const nextDismissed = { ...s.dismissedRunIdsByThread };
      delete nextMsgs[threadId];
      delete nextArts[threadId];
      delete nextStreaming[threadId];
      delete nextStatus[threadId];
      delete nextTraces[threadId];
      delete nextApprovals[threadId];
      delete nextSettled[threadId];
      delete nextAnchors[threadId];
      delete nextDismissed[threadId];
      return {
        threads: sortThreads(listRes.threads || []),
        messagesByThread: nextMsgs,
        artifactsByThread: nextArts,
        streamingByThread: nextStreaming,
        statusByThread: nextStatus,
        liveTracesByThread: nextTraces,
        approvalsByThread: nextApprovals,
        settledApprovalsByThread: nextSettled,
        chatRunAnchorsByThread: nextAnchors,
        dismissedRunIdsByThread: nextDismissed,
      };
    });
    if (get().runtime.active_thread_id === threadId) {
      await get().selectThread("default");
    }
  },

  clearThread: async (threadId) => {
    const tid = threadId || get().runtime.active_thread_id || "default";
    await api.clearThread(tid);
    set((s) =>
      withSyncedActive({
        ...s,
        messagesByThread: { ...s.messagesByThread, [tid]: [] },
        liveTracesByThread: { ...s.liveTracesByThread, [tid]: [] },
        streamingByThread: { ...s.streamingByThread, [tid]: null },
        statusByThread: { ...s.statusByThread, [tid]: "" },
        settledApprovalsByThread: { ...s.settledApprovalsByThread, [tid]: [] },
        chatRunAnchorsByThread: { ...s.chatRunAnchorsByThread, [tid]: [] },
        dismissedRunIdsByThread: { ...s.dismissedRunIdsByThread, [tid]: [] },
      })
    );
  },

  setTrustMode: async (mode) => {
    await api.setTrustMode(mode);
    set((s) => ({ runtime: { ...s.runtime, trust_mode: mode } }));
  },

  setDndMode: async (enabled) => {
    await api.setDndMode(enabled);
    set((s) => ({ runtime: { ...s.runtime, dnd_mode: enabled } }));
  },

  setOverlayCompact: async (compact) => {
    await api.setOverlayCompact(compact);
    set((s) => ({ runtime: { ...s.runtime, compact_overlay_mode: compact } }));
  },

  sendMessage: async ({ text, include_vision = false, attachments = [], context_refs = [] }) => {
    const s = get();
    const tid = s.runtime.active_thread_id || "default";
    const effectiveText =
      text.trim() ||
      (include_vision
        ? "Please inspect my screen."
        : attachments.length > 0
        ? "Please inspect the attached file(s)."
        : "");
    if (!effectiveText && attachments.length === 0) return;

    const localId = `local_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const userMsg: ChatMessage = {
      id: localId,
      thread_id: tid,
      role: "user",
      content: effectiveText,
      attachments,
      status: "sending",
      created_at: new Date().toISOString(),
    };
    set((prev) =>
      withSyncedActive({
        ...prev,
        messagesByThread: {
          ...prev.messagesByThread,
          [tid]: [...(prev.messagesByThread[tid] || []), userMsg],
        },
        liveTracesByThread: { ...prev.liveTracesByThread, [tid]: [] },
        statusByThread: { ...prev.statusByThread, [tid]: "Thinking..." },
      })
    );
    try {
      await api.sendChat({
        text: effectiveText,
        thread_id: tid,
        workspace_path: s.runtime.active_workspace_path,
        include_vision,
        attachments,
        context_refs,
        provider_override: s.selectedProvider || undefined,
        model_override: s.selectedModel || undefined,
        effort_override: s.selectedEffort !== "auto" ? s.selectedEffort : undefined,
        stream_mode: true,
      });
      set((prev) =>
        withSyncedActive({
          ...prev,
          messagesByThread: {
            ...prev.messagesByThread,
            [tid]: (prev.messagesByThread[tid] || []).map((m) =>
              m.id === localId ? { ...m, status: "sent" } : m
            ),
          },
        })
      );
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : "Failed to send message";
      set((prev) =>
        withSyncedActive({
          ...prev,
          statusByThread: { ...prev.statusByThread, [tid]: "" },
          messagesByThread: {
            ...prev.messagesByThread,
            [tid]: (prev.messagesByThread[tid] || []).map((m) =>
              m.id === localId ? { ...m, status: "error", error: errMsg } : m
            ),
          },
        })
      );
    }
  },

  cancelChat: async (threadId) => {
    const tid = threadId || get().runtime.active_thread_id || "default";
    set((s) =>
      withSyncedActive({
        ...s,
        statusByThread: { ...s.statusByThread, [tid]: "Stopping..." },
      })
    );
    try {
      const res = await api.cancelChat(tid);
      // Let WS chat_stream_end(cancelled=True) preserve partial streamingText and clear state.
      // Only force-clear immediately if backend reported nothing active or WS is disconnected.
      if (!res?.cancelled || !get().wsConnected) {
        set((s) =>
          withSyncedActive({
            ...s,
            streamingByThread: { ...s.streamingByThread, [tid]: null },
            statusByThread: { ...s.statusByThread, [tid]: "" },
          })
        );
      }
    } catch {
      set((s) =>
        withSyncedActive({
          ...s,
          streamingByThread: { ...s.streamingByThread, [tid]: null },
          statusByThread: { ...s.statusByThread, [tid]: "" },
        })
      );
    }
  },

  respondApproval: async (decision, threadId) => {
    const tid = threadId || get().runtime.active_thread_id || "default";
    const card = get().approvalsByThread[tid];
    if (!card || card.status === "submitting") return;

    set((s) =>
      withSyncedActive({
        ...s,
        approvalsByThread: {
          ...s.approvalsByThread,
          [tid]: { ...card, status: "submitting", error: undefined },
        },
      })
    );

    try {
      await api.sendApproval(card.approval_id, decision, tid);
      // Wait for WS approval_resolved; if WS is disconnected, resolve optimistically
      if (!get().wsConnected) {
        const outcome = decision === "approve" ? "approved" : "denied";
        set((s) =>
          withSyncedActive({
            ...s,
            approvalsByThread: { ...s.approvalsByThread, [tid]: null },
            settledApprovalsByThread: {
              ...s.settledApprovalsByThread,
              [tid]: [
                ...(s.settledApprovalsByThread[tid] || []).filter(
                  (a) => a.approval_id !== card.approval_id
                ),
                {
                  ...card,
                  status: "settled" as const,
                  outcome,
                  after_message_count:
                    card.after_message_count ?? (s.messagesByThread[tid] || []).length,
                },
              ].slice(-20),
            },
          })
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to submit approval";
      set((s) =>
        withSyncedActive({
          ...s,
          approvalsByThread: {
            ...s.approvalsByThread,
            [tid]: { ...card, status: "pending", error: msg },
          },
        })
      );
    }
  },

  cancelRun: async (runId) => {
    const res = await api.cancelRun(runId);
    await get().refreshRuns();
    return res;
  },

  dismissRun: (runId, threadId) => {
    if (!runId) return;
    const tid = threadId || get().runtime.active_thread_id || "default";
    set((s) => {
      const prevAnchors = s.chatRunAnchorsByThread[tid] || [];
      const prevDismissed = s.dismissedRunIdsByThread[tid] || [];
      return {
        chatRunAnchorsByThread: {
          ...s.chatRunAnchorsByThread,
          [tid]: prevAnchors.filter((a) => a.runId !== runId),
        },
        dismissedRunIdsByThread: {
          ...s.dismissedRunIdsByThread,
          [tid]: prevDismissed.includes(runId)
            ? prevDismissed
            : [...prevDismissed, runId].slice(-60),
        },
      };
    });
  },

  dismissRuns: (runIds, threadId) => {
    if (!runIds.length) return;
    const idSet = new Set(runIds);
    const tid = threadId || get().runtime.active_thread_id || "default";
    set((s) => {
      const prevAnchors = s.chatRunAnchorsByThread[tid] || [];
      const prevDismissed = s.dismissedRunIdsByThread[tid] || [];
      const mergedDismissed = Array.from(new Set([...prevDismissed, ...runIds])).slice(-60);
      return {
        chatRunAnchorsByThread: {
          ...s.chatRunAnchorsByThread,
          [tid]: prevAnchors.filter((a) => !idSet.has(a.runId)),
        },
        dismissedRunIdsByThread: {
          ...s.dismissedRunIdsByThread,
          [tid]: mergedDismissed,
        },
      };
    });
  },

  refreshRuns: async () => {
    try {
      const res = await api.getRuns();
      set({
        subagents: res.subagents || [],
        projectRuns: res.project_runs || [],
        shellJobs: res.shell_jobs || [],
        workerJobs: res.worker_jobs || [],
        rsiRuns: res.rsi_runs || [],
        ...(res.rsi_campaigns ? { rsiCampaigns: res.rsi_campaigns } : {}),
        ...(res.rsi_backlog ? { rsiBacklog: res.rsi_backlog } : {}),
        ...(res.merge_queue ? { mergeQueue: res.merge_queue } : {}),
      });
    } catch {
      // ignore transient poll errors
    }
  },

  refreshAutomationsAndSkills: async () => {
    const [aRes, sRes] = await Promise.all([api.listAutomations(), api.listSkills()]);
    set({ automations: aRes.automations || [], skills: sRes.skills || [] });
  },

  refreshMcp: async () => {
    const res = await api.getMcp();
    set({
      mcpServers: (res.servers as McpServerInfo[]) || [],
      mcpPresets: (res.presets as McpPreset[]) || [],
    });
  },

  handleWsMessage: (msg) => {
    const t = String(msg.type || "");
    const msgTid = String(msg.thread_id || "default");

    if (t === "set_pose" && msg.pose) {
      set((s) => ({ runtime: { ...s.runtime, mood: String(msg.pose) } }));
    } else if (t === "set_trust_mode" && msg.trust_mode) {
      set((s) => ({ runtime: { ...s.runtime, trust_mode: msg.trust_mode as TrustMode } }));
    } else if (t === "set_dnd_mode") {
      set((s) => ({ runtime: { ...s.runtime, dnd_mode: Boolean(msg.enabled) } }));
    } else if (t === "set_overlay_compact") {
      set((s) => ({ runtime: { ...s.runtime, compact_overlay_mode: Boolean(msg.compact) } }));
    } else if (t === "activity_status") {
      set({
        activityStatus: {
          kind: String(msg.kind || "idle"),
          label: String(msg.label || ""),
          detail: String(msg.detail || ""),
          ts: typeof msg.ts === "number" ? msg.ts : Date.now() / 1000,
        },
      });
    } else if (t === "chat_status") {
      const stVal = String(msg.status || "").toLowerCase();
      const isTerminal =
        stVal === "idle" || stVal === "cancelled" || stVal === "error" || stVal === "done";
      const detail = isTerminal ? "" : String(msg.detail || "Thinking...");
      set((s) =>
        withSyncedActive({
          ...s,
          statusByThread: { ...s.statusByThread, [msgTid]: detail },
        })
      );
    } else if (t === "chat_stream_start") {
      const streamId = String(msg.stream_id || `stream_${Date.now()}`);
      set((s) =>
        withSyncedActive({
          ...s,
          streamingByThread: { ...s.streamingByThread, [msgTid]: { streamId, text: "" } },
          statusByThread: { ...s.statusByThread, [msgTid]: "" },
        })
      );
    } else if (t === "chat_stream_delta") {
      const delta = String(msg.delta || "");
      const streamId = String(msg.stream_id || "stream");
      set((s) => {
        const cur = s.streamingByThread[msgTid];
        const nextStream: StreamingTurn = cur
          ? { streamId: cur.streamId || streamId, text: cur.text + delta }
          : { streamId, text: delta };
        return withSyncedActive({
          ...s,
          streamingByThread: { ...s.streamingByThread, [msgTid]: nextStream },
        });
      });
    } else if (t === "chat_stream_end") {
      set((s) => {
        const cur = s.streamingByThread[msgTid];
        const streamId = String(msg.stream_id || cur?.streamId || `stream_${Date.now()}`);
        const finalText = String(msg.text || cur?.text || "");
        const traces = s.liveTracesByThread[msgTid] || [];
        const cancelled = Boolean(msg.cancelled);
        const existingMsgs = s.messagesByThread[msgTid] || [];

        const shouldAppend = Boolean(finalText) || (cancelled && traces.length > 0);
        let nextMsgs = existingMsgs;
        if (shouldAppend) {
          const existingIdx = existingMsgs.findIndex(
            (m) => m.role === "assistant" && m.stream_id && m.stream_id === streamId
          );
          const built: ChatMessage = {
            id: `asst_${streamId}`,
            thread_id: msgTid,
            stream_id: streamId,
            role: "assistant",
            content: finalText || "(Cancelled)",
            mood: String(msg.mood || s.runtime.mood),
            provider: String(msg.provider || ""),
            model: String(msg.model || ""),
            subvocal: String(msg.subvocal || ""),
            cancelled,
            tool_traces: traces,
            created_at: new Date().toISOString(),
          };
          if (existingIdx >= 0) {
            nextMsgs = [...existingMsgs];
            nextMsgs[existingIdx] = { ...nextMsgs[existingIdx], ...built };
          } else {
            nextMsgs = [...existingMsgs, built];
          }
        }

        return withSyncedActive({
          ...s,
          streamingByThread: { ...s.streamingByThread, [msgTid]: null },
          statusByThread: { ...s.statusByThread, [msgTid]: "" },
          liveTracesByThread: { ...s.liveTracesByThread, [msgTid]: [] },
          messagesByThread: { ...s.messagesByThread, [msgTid]: nextMsgs },
        });
      });
    } else if (t === "chat_message") {
      const incoming = normalizeMessage(msg, msgTid);
      if (!incoming.content) return;

      set((s) => {
        const existingMsgs = s.messagesByThread[msgTid] || [];
        const streamId = incoming.stream_id;

        if (incoming.role === "user") {
          const updated = dedupeMessages(existingMsgs, [incoming]);
          return withSyncedActive({
            ...s,
            messagesByThread: { ...s.messagesByThread, [msgTid]: updated },
          });
        }

        // Correlate with existing stream_id bubble (from chat_stream_end) so traces & text never jump or duplicate
        if (streamId) {
          const idx = existingMsgs.findIndex(
            (m) => m.role === "assistant" && m.stream_id && m.stream_id === streamId
          );
          if (idx >= 0) {
            const nextMsgs = [...existingMsgs];
            const prev = nextMsgs[idx];
            nextMsgs[idx] = {
              ...prev,
              ...incoming,
              tool_traces:
                incoming.tool_traces && incoming.tool_traces.length > 0
                  ? incoming.tool_traces
                  : prev.tool_traces,
              subvocal: incoming.subvocal || prev.subvocal,
            };
            return withSyncedActive({
              ...s,
              statusByThread: { ...s.statusByThread, [msgTid]: "" },
              messagesByThread: { ...s.messagesByThread, [msgTid]: nextMsgs },
            });
          }
        }

        // Avoid duplicate if already added by chat_stream_end without stream_id match
        const last = existingMsgs[existingMsgs.length - 1];
        if (last && last.role === incoming.role && (last.content || last.text) === incoming.content) {
          const nextMsgs = [...existingMsgs];
          nextMsgs[nextMsgs.length - 1] = {
            ...last,
            ...incoming,
            tool_traces:
              incoming.tool_traces && incoming.tool_traces.length > 0
                ? incoming.tool_traces
                : last.tool_traces,
          };
          return withSyncedActive({
            ...s,
            statusByThread: { ...s.statusByThread, [msgTid]: "" },
            messagesByThread: { ...s.messagesByThread, [msgTid]: nextMsgs },
          });
        }

        const liveTraces = s.liveTracesByThread[msgTid] || [];
        const activeStream = s.streamingByThread[msgTid];
        const clearsStream = Boolean(streamId && activeStream?.streamId === streamId);

        const nextMsg: ChatMessage = {
          ...incoming,
          id: incoming.id ?? `msg_${Date.now()}`,
          tool_traces:
            incoming.tool_traces && incoming.tool_traces.length > 0
              ? incoming.tool_traces
              : liveTraces,
        };

        return withSyncedActive({
          ...s,
          statusByThread: { ...s.statusByThread, [msgTid]: "" },
          streamingByThread: clearsStream
            ? { ...s.streamingByThread, [msgTid]: null }
            : s.streamingByThread,
          liveTracesByThread: { ...s.liveTracesByThread, [msgTid]: [] },
          messagesByThread: {
            ...s.messagesByThread,
            [msgTid]: [...existingMsgs, nextMsg],
          },
        });
      });
    } else if (t === "chat_history" && Array.isArray(msg.messages)) {
      const incoming = msg.messages.map((m) => normalizeMessage(m, msgTid));
      set((s) =>
        withSyncedActive({
          ...s,
          messagesByThread: {
            ...s.messagesByThread,
            [msgTid]: dedupeMessages(s.messagesByThread[msgTid] || [], incoming, "history"),
          },
        })
      );
    } else if (t === "chat_cleared") {
      set((s) =>
        withSyncedActive({
          ...s,
          messagesByThread: { ...s.messagesByThread, [msgTid]: [] },
          liveTracesByThread: { ...s.liveTracesByThread, [msgTid]: [] },
          streamingByThread: { ...s.streamingByThread, [msgTid]: null },
          statusByThread: { ...s.statusByThread, [msgTid]: "" },
          settledApprovalsByThread: { ...s.settledApprovalsByThread, [msgTid]: [] },
          chatRunAnchorsByThread: { ...s.chatRunAnchorsByThread, [msgTid]: [] },
          dismissedRunIdsByThread: { ...s.dismissedRunIdsByThread, [msgTid]: [] },
        })
      );
    } else if (t === "tool_trace") {
      const trace: ToolTrace = {
        trace_id: String(msg.trace_id || ""),
        tool_name: String(msg.tool_name || ""),
        status: String(msg.status || "running"),
        args_preview: String(msg.args_preview || ""),
        summary: String(msg.summary || ""),
        output_preview: String(msg.output_preview || ""),
        duration_ms: Number(msg.duration_ms || 0),
        ts: typeof msg.ts === "number" ? msg.ts : Date.now() / 1000,
      };
      set((s) => {
        const cur = s.liveTracesByThread[msgTid] || [];
        const idx = cur.findIndex((x) => x.trace_id && x.trace_id === trace.trace_id);
        const next = [...cur];
        if (idx >= 0) next[idx] = trace;
        else next.push(trace);
        return withSyncedActive({
          ...s,
          liveTracesByThread: { ...s.liveTracesByThread, [msgTid]: next },
        });
      });
    } else if (t === "approval_request") {
      const card = normalizeApproval(msg, msgTid);
      if (!card) return;
      const tid = card.thread_id || msgTid;
      set((s) =>
        withSyncedActive({
          ...s,
          approvalsByThread: {
            ...s.approvalsByThread,
            [tid]: {
              ...card,
              after_message_count: (s.messagesByThread[tid] || []).length,
            },
          },
        })
      );
    } else if (t === "approval_resolved") {
      const aid = String(msg.approval_id || "");
      const outcome = String(msg.outcome || "approved");
      const reason = String(msg.reason || "");
      set((s) => {
        let targetTid = msg.thread_id ? String(msg.thread_id) : "";
        let matchedCard: ApprovalRequestPayload | null = null;
        if (targetTid && s.approvalsByThread[targetTid]?.approval_id === aid) {
          matchedCard = s.approvalsByThread[targetTid];
        } else {
          for (const [k, v] of Object.entries(s.approvalsByThread)) {
            if (v && v.approval_id === aid) {
              targetTid = k;
              matchedCard = v;
              break;
            }
          }
        }
        if (!targetTid) targetTid = msgTid;
        const anchorCount =
          matchedCard?.after_message_count !== undefined
            ? matchedCard.after_message_count
            : (s.messagesByThread[targetTid] || []).length;
        const settledEntry: ApprovalRequestPayload = matchedCard
          ? { ...matchedCard, status: "settled", outcome, reason, after_message_count: anchorCount }
          : {
              approval_id: aid,
              tool_name: String(msg.tool_name || "tool"),
              title: `Tool Approval (${outcome})`,
              summary: reason || `Approval ${outcome}`,
              details: [],
              risk: "medium",
              expires_in_s: 0,
              thread_id: targetTid,
              status: "settled",
              outcome,
              reason,
              after_message_count: anchorCount,
            };
        const prevSettled = s.settledApprovalsByThread[targetTid] || [];
        const existingSettled = prevSettled.find((x) => x.approval_id === aid);
        const alreadyFinal =
          existingSettled &&
          (existingSettled.outcome === "approved" || existingSettled.outcome === "denied");
        const isDowngradeOutcome =
          outcome === "stale" || outcome === "expired" || outcome === "superseded";
        if (alreadyFinal && isDowngradeOutcome) {
          return withSyncedActive({
            ...s,
            approvalsByThread: {
              ...s.approvalsByThread,
              [targetTid]:
                s.approvalsByThread[targetTid]?.approval_id === aid
                  ? null
                  : s.approvalsByThread[targetTid] || null,
            },
          });
        }
        return withSyncedActive({
          ...s,
          approvalsByThread: {
            ...s.approvalsByThread,
            [targetTid]:
              s.approvalsByThread[targetTid]?.approval_id === aid
                ? null
                : s.approvalsByThread[targetTid] || null,
          },
          settledApprovalsByThread: {
            ...s.settledApprovalsByThread,
            [targetTid]: [
              ...prevSettled.filter((x) => x.approval_id !== aid),
              settledEntry,
            ].slice(-20),
          },
        });
      });
    } else if (t === "chat_artifact" && msg.artifact) {
      const art = msg.artifact as ThreadArtifact;
      const tid = String(art.thread_id || msgTid);
      set((s) =>
        withSyncedActive({
          ...s,
          artifactsByThread: {
            ...s.artifactsByThread,
            [tid]: [art, ...(s.artifactsByThread[tid] || [])],
          },
          activeArtifact: art,
          inspectorOpen: true,
          inspectorTab: "artifacts",
        })
      );
    } else if (t === "subagent_update" && msg.subagent) {
      const sub = msg.subagent as SubagentInfo;
      const tid = sub.thread_id || (msg.thread_id ? String(msg.thread_id) : undefined);
      const normSub: SubagentInfo = { ...sub, thread_id: tid };
      set((s) => {
        const others = s.subagents.filter((x) => x.id !== normSub.id);
        const active = isSubagentActive(normSub);
        const dismissed = tid ? s.dismissedRunIdsByThread[tid] || [] : [];
        const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, tid, normSub.id) : s.dismissedRunIdsByThread;
        const shouldAnchor = Boolean(tid) && (active || !dismissed.includes(normSub.id));
        return {
          subagents: [normSub, ...others],
          dismissedRunIdsByThread: nextDismissed,
          chatRunAnchorsByThread: shouldAnchor
            ? anchorRunToThread(
                s.chatRunAnchorsByThread,
                tid,
                normSub.id,
                (s.messagesByThread[tid!] || []).length
              )
            : s.chatRunAnchorsByThread,
        };
      });
    } else if (t === "project_progress") {
      const runId = msg.run_id ?? msg.id;
      if (runId === undefined || runId === null) return;
      const tid = msg.thread_id ? String(msg.thread_id) : undefined;
      set((s) => {
        const existingIdx = s.projectRuns.findIndex(
          (r) => String(r.run_id ?? r.id) === String(runId)
        );
        const prev = existingIdx >= 0 ? s.projectRuns[existingIdx] : ({} as ProjectRunInfo);
        const updated: ProjectRunInfo = {
          ...prev,
          id: runId as number | string,
          run_id: runId as number | string,
          index: typeof msg.index === "number" ? msg.index : prev.index,
          summary: msg.summary !== undefined ? String(msg.summary) : prev.summary,
          status: String(msg.status || prev.status || "running"),
          slug: msg.slug !== undefined ? String(msg.slug) : prev.slug,
          thread_id: tid || prev.thread_id,
        };
        const nextRuns = [...s.projectRuns];
        if (existingIdx >= 0) nextRuns[existingIdx] = updated;
        else nextRuns.unshift(updated);
        const runKey = `proj:${runId}`;
        const effTid = updated.thread_id;
        const active = isProjectRunActive(updated);
        const dismissed = effTid ? s.dismissedRunIdsByThread[effTid] || [] : [];
        const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, effTid, runKey) : s.dismissedRunIdsByThread;
        const shouldAnchor = Boolean(effTid) && (active || !dismissed.includes(runKey));
        return {
          projectRuns: nextRuns,
          dismissedRunIdsByThread: nextDismissed,
          chatRunAnchorsByThread: shouldAnchor
            ? anchorRunToThread(
                s.chatRunAnchorsByThread,
                effTid,
                runKey,
                (s.messagesByThread[effTid!] || []).length
              )
            : s.chatRunAnchorsByThread,
        };
      });
    } else if (t === "shell_job_update") {
      const taskId = String(msg.task_id || "");
      if (!taskId) return;
      const tid = msg.thread_id ? String(msg.thread_id) : undefined;
      set((s) => {
        const idx = s.shellJobs.findIndex((j) => j.task_id === taskId);
        const prev = idx >= 0 ? s.shellJobs[idx] : ({} as ShellJobInfo);
        const updated: ShellJobInfo = {
          ...prev,
          task_id: taskId,
          command: msg.command !== undefined ? String(msg.command) : prev.command || "",
          status: String(msg.status || prev.status || "running"),
          pid: msg.pid !== undefined ? (msg.pid as number | null) : prev.pid,
          returncode:
            msg.returncode !== undefined ? (msg.returncode as number | null) : prev.returncode,
          stdout_tail:
            msg.stdout_tail !== undefined ? String(msg.stdout_tail) : prev.stdout_tail,
          stderr_tail:
            msg.stderr_tail !== undefined ? String(msg.stderr_tail) : prev.stderr_tail,
          thread_id: tid || prev.thread_id,
        };
        const nextJobs = [...s.shellJobs];
        if (idx >= 0) nextJobs[idx] = updated;
        else nextJobs.unshift(updated);
        const runKey = `shell:${taskId}`;
        const effTid = updated.thread_id;
        const active = isShellJobActive(updated);
        const dismissed = effTid ? s.dismissedRunIdsByThread[effTid] || [] : [];
        const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, effTid, runKey) : s.dismissedRunIdsByThread;
        const shouldAnchor = Boolean(effTid) && (active || !dismissed.includes(runKey));
        return {
          shellJobs: nextJobs,
          dismissedRunIdsByThread: nextDismissed,
          chatRunAnchorsByThread: shouldAnchor
            ? anchorRunToThread(
                s.chatRunAnchorsByThread,
                effTid,
                runKey,
                (s.messagesByThread[effTid!] || []).length
              )
            : s.chatRunAnchorsByThread,
        };
      });
    } else if (t === "worker_job_update") {
      const jobId = msg.job_id ?? msg.id;
      if (jobId === undefined || jobId === null) return;
      const tid = msg.thread_id ? String(msg.thread_id) : undefined;
      set((s) => {
        const idx = s.workerJobs.findIndex((j) => String(j.job_id ?? j.id) === String(jobId));
        const prev = idx >= 0 ? s.workerJobs[idx] : ({} as WorkerJobInfo);
        const updated: WorkerJobInfo = {
          ...prev,
          id: jobId as number | string,
          job_id: jobId as number | string,
          job_type: msg.job_type !== undefined ? String(msg.job_type) : prev.job_type || "worker",
          status: String(msg.status || prev.status || "running"),
          title: msg.title !== undefined ? String(msg.title) : prev.title,
          summary: msg.summary !== undefined ? String(msg.summary) : prev.summary,
          error: msg.error !== undefined ? String(msg.error) : prev.error,
          duration_ms:
            typeof msg.duration_ms === "number" ? msg.duration_ms : prev.duration_ms,
          thread_id: tid || prev.thread_id,
        };
        const nextJobs = [...s.workerJobs];
        if (idx >= 0) nextJobs[idx] = updated;
        else nextJobs.unshift(updated);
        const runKey = `job:${jobId}`;
        const effTid = updated.thread_id;
        const active = isWorkerJobActive(updated);
        const dismissed = effTid ? s.dismissedRunIdsByThread[effTid] || [] : [];
        const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, effTid, runKey) : s.dismissedRunIdsByThread;
        const shouldAnchor = Boolean(effTid) && (active || !dismissed.includes(runKey));
        return {
          workerJobs: nextJobs,
          dismissedRunIdsByThread: nextDismissed,
          chatRunAnchorsByThread: shouldAnchor
            ? anchorRunToThread(
                s.chatRunAnchorsByThread,
                effTid,
                runKey,
                (s.messagesByThread[effTid!] || []).length
              )
            : s.chatRunAnchorsByThread,
        };
      });
    } else if (t === "rsi_run_update") {
      const runId = msg.run_id ?? msg.id;
      if (runId === undefined || runId === null) return;
      const tid = msg.thread_id ? String(msg.thread_id) : undefined;
      set((s) => {
        const idx = s.rsiRuns.findIndex((r) => String(r.run_id ?? r.id) === String(runId));
        const prev = idx >= 0 ? s.rsiRuns[idx] : ({} as RsiRunInfo);
        const updated: RsiRunInfo = {
          ...prev,
          id: runId as number | string,
          run_id: runId as number | string,
          status: String(msg.status || prev.status || "diagnosing"),
          phase: msg.phase !== undefined ? String(msg.phase) : prev.phase,
          summary: msg.summary !== undefined ? String(msg.summary) : prev.summary,
          score_before:
            msg.score_before !== undefined ? (msg.score_before as number | null) : prev.score_before,
          score_after:
            msg.score_after !== undefined ? (msg.score_after as number | null) : prev.score_after,
          builder_backend:
            msg.builder_backend !== undefined ? String(msg.builder_backend) : prev.builder_backend,
          campaign_id:
            msg.campaign_id !== undefined ? (msg.campaign_id as number | null) : prev.campaign_id,
          thread_id: tid || prev.thread_id,
        };
        const nextRuns = [...s.rsiRuns];
        if (idx >= 0) nextRuns[idx] = updated;
        else nextRuns.unshift(updated);
        const runKey = `rsi:${runId}`;
        const effTid = updated.thread_id;
        const active = isRsiRunActive(updated);
        const dismissed = effTid ? s.dismissedRunIdsByThread[effTid] || [] : [];
        const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, effTid, runKey) : s.dismissedRunIdsByThread;
        const shouldAnchor = Boolean(effTid) && (active || !dismissed.includes(runKey));
        return {
          rsiRuns: nextRuns,
          dismissedRunIdsByThread: nextDismissed,
          chatRunAnchorsByThread: shouldAnchor
            ? anchorRunToThread(
                s.chatRunAnchorsByThread,
                effTid,
                runKey,
                (s.messagesByThread[effTid!] || []).length
              )
            : s.chatRunAnchorsByThread,
        };
      });
    } else if (t === "rsi_campaign_update") {
      const cid = Number(msg.campaign_id);
      if (!Number.isFinite(cid)) return;
      set((s) => {
        const idx = s.rsiCampaigns.findIndex((c) => Number(c.campaign_id ?? c.id) === cid);
        const prev = idx >= 0 ? s.rsiCampaigns[idx] : ({ id: cid, goal: "", status: "running" } as RsiCampaignInfo);
        const updated: RsiCampaignInfo = {
          ...prev,
          id: cid,
          campaign_id: cid,
          goal: msg.goal !== undefined && String(msg.goal) ? String(msg.goal) : prev.goal,
          status: String(msg.status || prev.status || "running"),
          total_runs: typeof msg.total_runs === "number" ? msg.total_runs : prev.total_runs,
          completed_runs: typeof msg.completed_runs === "number" ? msg.completed_runs : prev.completed_runs,
          merged_runs: typeof msg.merged_runs === "number" ? msg.merged_runs : prev.merged_runs,
          failed_runs: typeof msg.failed_runs === "number" ? msg.failed_runs : prev.failed_runs,
          run_ids: Array.isArray(msg.run_ids) ? (msg.run_ids as number[]) : prev.run_ids,
        };
        const next = [...s.rsiCampaigns];
        if (idx >= 0) next[idx] = updated;
        else next.unshift(updated);
        return { rsiCampaigns: next };
      });
    } else if (t === "rsi_merge_queue_update") {
      set({
        mergeQueue: {
          queued_run_ids: Array.isArray(msg.queued_run_ids) ? (msg.queued_run_ids as number[]) : [],
          merging_run_id:
            typeof msg.merging_run_id === "number" ? msg.merging_run_id : null,
          merged_run_ids: Array.isArray(msg.merged_run_ids) ? (msg.merged_run_ids as number[]) : [],
          pending_restart: Boolean(msg.pending_restart),
        },
      });
    } else if (t === "agent_todos_update") {
      const items = Array.isArray(msg.items) ? (msg.items as AgentTodoItem[]) : [];
      set((s) => ({
        todosByThread: {
          ...s.todosByThread,
          [msgTid]: items,
        },
      }));
    } else if (t === "thread_updated") {
      const tid = String(msg.thread_id || "");
      if (!tid) return;
      set((s) => {
        const exists = s.threads.some((th) => th.id === tid);
        if (!exists) {
          void api.listThreads().then((res) => {
            if (res.threads) {
              set({ threads: sortThreads(res.threads) });
            }
          });
          return s;
        }
        const nextThreads = s.threads.map((th) =>
          th.id === tid
            ? {
                ...th,
                title: msg.title !== undefined ? String(msg.title) : th.title,
                pinned: msg.pinned !== undefined ? Boolean(msg.pinned) : th.pinned,
                workspace_path:
                  msg.workspace_path !== undefined
                    ? String(msg.workspace_path)
                    : th.workspace_path,
                updated_at:
                  msg.updated_at !== undefined && msg.updated_at !== ""
                    ? String(msg.updated_at)
                    : th.updated_at,
              }
            : th
        );
        return { threads: sortThreads(nextThreads) };
      });
    } else if (t === "voice_state") {
      set({
        voiceState: {
          state: String(msg.state || "idle"),
          level: Number(msg.level || 0),
          live_mode: Boolean(msg.live_mode),
        },
      });
    }
  },
}));
