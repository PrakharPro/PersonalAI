import { create } from "zustand";
import { api, type CancelRunResponse } from "./api";
import type {
  ActiveDecreeState,
  ActivityStatus,
  AgentTodoItem,
  ApprovalRequestPayload,
  AttachmentMeta,
  AutomationItem,
  CanvasMode,
  CapabilitiesTab,
  CelestiaTab,
  CelestiaToast,
  ChatMessage,
  CheckpointInfo,
  CompanionRuntimeState,
  ForgedToolInfo,
  GoalPlan,
  McpPreset,
  McpServerInfo,
  MeetingTurn,
  MergeQueueState,
  MiniAppInfo,
  MissionFinding,
  MissionInfo,
  NavSection,
  PersonaSettingsState,
  ProjectRunInfo,
  ProviderCatalogEntry,
  QueuedPrompt,
  RsiBacklogItem,
  RsiCampaignInfo,
  RsiRunInfo,
  RunTimelineAnchor,
  SettingsTab,
  ShadeMessageMeta,
  ShellJobInfo,
  SkillItem,
  StreamingTurn,
  SubagentInfo,
  TeamRunInfo,
  ThemeId,
  ThreadArtifact,
  ThreadSummary,
  ToolTrace,
  TrustMode,
  VoicePresetInfo,
  WorkerJobInfo,
  WorkflowDef,
  WorkflowRunInfo,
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

export function normalizeThemeId(raw?: string | null): ThemeId {
  const s = String(raw || "").trim().toLowerCase();
  if (s === "midnight") return "midnight";
  if (s === "daylight" || s === "paper" || s === "light") return "daylight";
  return "obsidian";
}

export function defaultCanvasModeForArtifact(art: ThreadArtifact | null): CanvasMode {
  if (!art) return "preview";
  const k = String(art.kind || "").toLowerCase();
  const lang = String(art.language || "").toLowerCase();
  if (k === "diff" || lang === "diff" || lang === "patch") return "diff";
  if (
    k === "html" ||
    k === "react" ||
    k === "mermaid" ||
    k === "svg" ||
    k === "markdown" ||
    k === "image" ||
    lang === "html" ||
    lang === "jsx" ||
    lang === "tsx" ||
    lang === "svg" ||
    lang === "mermaid" ||
    lang === "markdown" ||
    lang === "md"
  ) {
    return "preview";
  }
  return "code";
}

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
  const thinkingStr = m.thinking ? String(m.thinking) : m.subvocal ? String(m.subvocal) : undefined;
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
    thinking: thinkingStr,
    source: m.source ? String(m.source) : undefined,
    provider: m.provider ? String(m.provider) : undefined,
    model: m.model ? String(m.model) : undefined,
    used_vision: Boolean(m.used_vision),
    cancelled: Boolean(m.cancelled),
    tool_traces: Array.isArray(m.tool_traces) ? (m.tool_traces as ToolTrace[]) : undefined,
    attachments: Array.isArray(m.attachments) ? (m.attachments as AttachmentMeta[]) : undefined,
    shade_meta:
      m.shade_meta && typeof m.shade_meta === "object" && !Array.isArray(m.shade_meta)
        ? (m.shade_meta as ShadeMessageMeta)
        : undefined,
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
    thinking: incoming.thinking || base.thinking || incoming.subvocal || base.subvocal,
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
    shade_meta: incoming.shade_meta ?? base.shade_meta,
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

    if (msg.stream_id) {
      const streamIdx = result.findIndex(
        (r) => r.role === msg.role && r.stream_id && r.stream_id === msg.stream_id
      );
      if (streamIdx >= 0) {
        result[streamIdx] = mergeMessage(result[streamIdx], msg);
        continue;
      }
    }

    const msgIsTemp = isTempId(msg.id);
    let bestIdx = -1;
    let bestDiff = Number.POSITIVE_INFINITY;

    for (let i = result.length - 1; i >= 0; i -= 1) {
      const r = result[i];
      if (r.role !== msg.role || (r.content || r.text || "") !== content) continue;
      const rIsTemp = isTempId(r.id);
      const rMs = parseTimestampMs(r.created_at ?? r.ts);

      if (rIsTemp !== msgIsTemp) {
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

function assignArtifactVersions(list: ThreadArtifact[]): ThreadArtifact[] {
  // Oldest first for version numbering, then restore descending/current order
  const chronological = [...list].reverse();
  const counts = new Map<string, number>();
  const versioned = chronological.map((a) => {
    const key = (a.file_path || a.title || a.kind || "artifact").trim().toLowerCase();
    const nextVer = (counts.get(key) || 0) + 1;
    counts.set(key, nextVer);
    return { ...a, version: a.version ?? nextVer };
  });
  return versioned.reverse();
}

// High-frequency rAF token accumulation buffer (eliminates 60-100Hz full-store churn)
interface PendingDeltaEntry {
  streamId: string;
  textDelta: string;
  thinkingDelta: string;
}
const pendingStreamBuffers: Record<string, PendingDeltaEntry> = {};
let streamRafId: number | null = null;

export interface WorkbenchStore {
  ready: boolean;
  wsConnected: boolean;
  wsUrl: string;
  theme: ThemeId;
  nav: NavSection;
  capabilitiesTab: CapabilitiesTab;
  railCollapsed: boolean;
  mobileRailOpen: boolean;
  canvasOpen: boolean;
  canvasWidth: number;
  canvasMode: CanvasMode;
  commandPaletteOpen: boolean;
  settingsModalOpen: boolean;
  settingsTab: SettingsTab;

  runtime: CompanionRuntimeState;
  personaSettings: PersonaSettingsState;
  models: ProviderCatalogEntry[];
  selectedProvider: string;
  selectedModel: string;
  selectedEffort: string;

  threads: ThreadSummary[];
  messagesByThread: Record<string, ChatMessage[]>;
  artifactsByThread: Record<string, ThreadArtifact[]>;
  activeArtifactByThread: Record<string, ThreadArtifact | null>;
  streamingByThread: Record<string, StreamingTurn | null>;
  statusByThread: Record<string, string>;
  liveTracesByThread: Record<string, ToolTrace[]>;
  approvalsByThread: Record<string, ApprovalRequestPayload | null>;
  settledApprovalsByThread: Record<string, ApprovalRequestPayload[]>;
  chatRunAnchorsByThread: Record<string, RunTimelineAnchor[]>;
  dismissedRunIdsByThread: Record<string, string[]>;
  queuedPromptsByThread: Record<string, QueuedPrompt[]>;
  runDiffsByKey: Record<string, string>;

  // Active-thread mirrored slices
  messages: ChatMessage[];
  artifacts: ThreadArtifact[];
  activeArtifact: ThreadArtifact | null;
  liveTraces: ToolTrace[];
  pendingApproval: ApprovalRequestPayload | null;
  streamingId: string | null;
  streamingText: string;
  streamingThinking: string;
  statusText: string;
  activeTodos: AgentTodoItem[];
  queuedPrompts: QueuedPrompt[];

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
  resyncAfterReconnect: () => Promise<void>;
  setWsConnected: (connected: boolean) => void;
  setTheme: (theme: ThemeId) => void;
  setNav: (nav: NavSection, subTab?: CapabilitiesTab) => void;
  setCapabilitiesTab: (tab: CapabilitiesTab) => void;
  toggleRail: () => void;
  setMobileRailOpen: (open: boolean) => void;
  setCanvasOpen: (open: boolean, mode?: CanvasMode) => void;
  setCanvasWidth: (width: number) => void;
  setCanvasMode: (mode: CanvasMode) => void;
  openArtifact: (art: ThreadArtifact, mode?: CanvasMode) => void;
  setCommandPaletteOpen: (open: boolean) => void;
  openSettingsModal: (tab?: SettingsTab) => void;
  closeSettingsModal: () => void;
  navigateRoute: (route: string, threadId?: string) => void;
  setModelSelection: (provider: string, model: string) => void;
  setEffortSelection: (effort: string) => void;

  selectThread: (threadId: string) => Promise<void>;
  createThread: (title?: string, workspacePath?: string) => Promise<void>;
  renameThread: (threadId: string, title: string) => Promise<void>;
  togglePinThread: (threadId: string) => Promise<void>;
  setThreadWorkspace: (threadId: string, workspacePath: string) => Promise<void>;
  deleteThread: (threadId: string) => Promise<void>;
  clearThread: (threadId?: string) => Promise<void>;
  rewindAndSend: (
    keepCount: number,
    payload: {
      text: string;
      include_vision?: boolean;
      attachments?: AttachmentMeta[];
      context_refs?: string[];
    }
  ) => Promise<void>;
  branchThreadFrom: (upToCount?: number, title?: string) => Promise<void>;
  setTrustMode: (mode: TrustMode) => Promise<void>;
  cycleTrustMode: () => Promise<void>;
  setDndMode: (enabled: boolean) => Promise<void>;
  setOverlayCompact: (compact: boolean) => Promise<void>;
  sendMessage: (payload: {
    text: string;
    include_vision?: boolean;
    attachments?: AttachmentMeta[];
    context_refs?: string[];
  }) => Promise<void>;
  enqueuePrompt: (payload: {
    text: string;
    include_vision?: boolean;
    attachments?: AttachmentMeta[];
    context_refs?: string[];
  }) => void;
  removeQueuedPrompt: (promptId: string, threadId?: string) => void;
  cancelChat: (threadId?: string) => Promise<void>;
  respondApproval: (decision: "approve" | "deny", threadId?: string) => Promise<void>;
  cancelRun: (runId: string) => Promise<CancelRunResponse>;
  dismissRun: (runId: string, threadId?: string) => void;
  dismissRuns: (runIds: string[], threadId?: string) => void;
  refreshRuns: () => Promise<void>;
  refreshAutomationsAndSkills: () => Promise<void>;
  refreshMcp: () => Promise<void>;
  handleWsMessage: (msg: Record<string, unknown>) => void;

  // v6 IDE & Mission Control state
  terminalOpen: boolean;
  setTerminalOpen: (open: boolean) => void;
  toggleTerminal: () => void;
  voiceOrbOpen: boolean;
  setVoiceOrbOpen: (open: boolean) => void;
  railTab: "threads" | "files";
  setRailTab: (t: "threads" | "files") => void;
  teamRuns: TeamRunInfo[];
  refreshTeams: () => Promise<void>;
  workflows: WorkflowDef[];
  workflowRuns: WorkflowRunInfo[];
  refreshWorkflows: () => Promise<void>;
  voicePresets: VoicePresetInfo[];
  selectedVoicePreset: string;
  setSelectedVoicePreset: (id: string) => void;
  refreshVoicePresets: () => Promise<void>;
  voiceTranscript: string;
  v6Progress: { indexer?: string; research?: string; computerUse?: string };
  composerInjectedText: string;
  composerInjectedRef: string;
  composerDraftNonce: number;
  injectComposerPrompt: (text: string) => void;
  injectComposerRef: (ref: string) => void;
  updateActiveArtifactContent: (content: string) => void;
  handleV6Event: (msg: Record<string, unknown>) => void;

  // v7 APEX state
  councilMode: boolean;
  setCouncilMode: (enabled: boolean) => void;
  missions: MissionInfo[];
  missionFindings: MissionFinding[];
  refreshMissions: () => Promise<void>;
  forgedTools: ForgedToolInfo[];
  refreshForgedTools: () => Promise<void>;
  checkpoints: CheckpointInfo[];
  refreshCheckpoints: () => Promise<void>;
  appendLocalMessages: (msgs: ChatMessage[], threadId?: string) => void;

  // v8 SINGULARITY state
  miniApps: MiniAppInfo[];
  refreshMiniApps: () => Promise<void>;
  goalPlans: GoalPlan[];
  refreshGoalPlans: () => Promise<void>;

  // v9 CELESTIA state
  celestiaMode: boolean;
  setCelestiaMode: (enabled: boolean) => void;
  celestiaTab: CelestiaTab;
  setCelestiaTab: (t: CelestiaTab) => void;

  // v11 Heavenly Principles, Shades, Conclave & Token Optimizer state
  celestiaShadeFilter: string;
  selectedMeetingId: string;
  unreadCelestiaCount: number;
  celestiaVersion: number;
  celestiaToasts: CelestiaToast[];
  pendingShadeMetaByThread: Record<string, ShadeMessageMeta | null>;
  activeDecree: ActiveDecreeState | null;
  liveMeetingTranscript: Record<string, MeetingTurn[]>;
  openCelestiaTab: (tab: CelestiaTab, shadeFilter?: string, meetingId?: string) => void;
  setCelestiaShadeFilter: (shadeId: string) => void;
  setSelectedMeetingId: (meetingId: string) => void;
  dismissCelestiaToast: (id: string) => void;
  clearUnreadCelestia: () => void;
}

function withSyncedActive<T extends WorkbenchStore>(next: T): T {
  const tid = next.runtime.active_thread_id || "default";
  const stream = next.streamingByThread[tid] || null;
  const threadArts = next.artifactsByThread[tid] || [];
  const activeArt = next.activeArtifactByThread[tid] ?? threadArts[0] ?? null;
  return {
    ...next,
    messages: next.messagesByThread[tid] || [],
    artifacts: threadArts,
    activeArtifact: activeArt,
    liveTraces: next.liveTracesByThread[tid] || [],
    pendingApproval: next.approvalsByThread[tid] || null,
    streamingId: stream?.streamId || null,
    streamingText: stream?.text || "",
    streamingThinking: stream?.thinking || "",
    statusText: next.statusByThread[tid] || "",
    activeTodos: next.todosByThread[tid] || [],
    queuedPrompts: next.queuedPromptsByThread[tid] || [],
  };
}

function readInitialCanvasWidth(): number {
  try {
    const saved = Number(localStorage.getItem("kiri_canvas_width") || 0);
    if (Number.isFinite(saved) && saved >= 360 && saved <= 1400) return saved;
  } catch {
    // ignore
  }
  return 540;
}

export const useWorkbenchStore = create<WorkbenchStore>((set, get) => {
  const flushPendingStreamBuffers = (onlyTid?: string) => {
    const tids = onlyTid ? (pendingStreamBuffers[onlyTid] ? [onlyTid] : []) : Object.keys(pendingStreamBuffers);
    if (tids.length === 0) return;

    const snapshot: Record<string, PendingDeltaEntry> = {};
    for (const k of tids) {
      snapshot[k] = pendingStreamBuffers[k];
      delete pendingStreamBuffers[k];
    }

    set((s) => {
      const nextMap = { ...s.streamingByThread };
      for (const [tid, buf] of Object.entries(snapshot)) {
        const cur = nextMap[tid];
        nextMap[tid] = cur
          ? {
              ...cur,
              streamId: cur.streamId || buf.streamId,
              text: cur.text + buf.textDelta,
              thinking: cur.thinking + buf.thinkingDelta,
            }
          : {
              streamId: buf.streamId,
              text: buf.textDelta,
              thinking: buf.thinkingDelta,
            };
      }
      return withSyncedActive({
        ...s,
        streamingByThread: nextMap,
      });
    });
  };

  const scheduleStreamFlush = () => {
    if (streamRafId !== null) return;
    streamRafId = window.requestAnimationFrame(() => {
      streamRafId = null;
      flushPendingStreamBuffers();
    });
  };

  const maybeDrainQueuedPrompt = (tid: string) => {
    const queued = get().queuedPromptsByThread[tid] || [];
    if (queued.length === 0) return;
    const [nextItem, ...rest] = queued;
    set((s) =>
      withSyncedActive({
        ...s,
        queuedPromptsByThread: { ...s.queuedPromptsByThread, [tid]: rest },
      })
    );
    window.setTimeout(() => {
      if (get().runtime.active_thread_id !== tid) {
        // Send explicitly on target thread even if user switched threads
        void api.sendChat({
          text: nextItem.text,
          thread_id: tid,
          include_vision: Boolean(nextItem.include_vision),
          attachments: nextItem.attachments || [],
          context_refs: nextItem.context_refs || [],
          stream_mode: true,
        });
      } else {
        void get().sendMessage({
          text: nextItem.text,
          include_vision: nextItem.include_vision,
          attachments: nextItem.attachments,
          context_refs: nextItem.context_refs,
        });
      }
    }, 30);
  };

  return {
    ready: false,
    wsConnected: false,
    wsUrl: "ws://127.0.0.1:8765",
    theme: normalizeThemeId(localStorage.getItem("kiri_theme")),
    nav: "chat",
    capabilitiesTab: "skills",
    railCollapsed: false,
    mobileRailOpen: false,
    canvasOpen: false,
    canvasWidth: readInitialCanvasWidth(),
    canvasMode: "preview",
    terminalOpen: false,
    voiceOrbOpen: false,
    railTab: "threads",
    teamRuns: [],
    workflows: [],
    workflowRuns: [],
    voicePresets: [],
    selectedVoicePreset: "aria",
    voiceTranscript: "",
    v6Progress: {},
    composerInjectedText: "",
    composerInjectedRef: "",
    composerDraftNonce: 0,
    councilMode: false,
    missions: [],
    missionFindings: [],
    forgedTools: [],
    checkpoints: [],
    miniApps: [],
    goalPlans: [],
    celestiaMode: false,
    celestiaTab: "throne",
    celestiaShadeFilter: "",
    selectedMeetingId: "",
    unreadCelestiaCount: 0,
    celestiaVersion: 0,
    celestiaToasts: [],
    pendingShadeMetaByThread: {},
    activeDecree: null,
    liveMeetingTranscript: {},
    commandPaletteOpen: false,
    settingsModalOpen: false,
    settingsTab: "general",

    runtime: DEFAULT_RUNTIME,
    personaSettings: {},
    models: [],
    selectedProvider: "",
    selectedModel: "",
    selectedEffort: "auto",

    threads: [],
    messagesByThread: { default: [] },
    artifactsByThread: { default: [] },
    activeArtifactByThread: {},
    streamingByThread: {},
    statusByThread: {},
    liveTracesByThread: {},
    approvalsByThread: {},
    settledApprovalsByThread: {},
    chatRunAnchorsByThread: {},
    dismissedRunIdsByThread: {},
    queuedPromptsByThread: {},
    runDiffsByKey: {},

    messages: [],
    artifacts: [],
    activeArtifact: null,
    liveTraces: [],
    pendingApproval: null,
    streamingId: null,
    streamingText: "",
    streamingThinking: "",
    statusText: "",
    activeTodos: [],
    queuedPrompts: [],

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
        const theme = normalizeThemeId(localStorage.getItem("kiri_theme") || (data.theme as string));
        document.documentElement.setAttribute("data-theme", theme);
        const st = (data.state || DEFAULT_RUNTIME) as CompanionRuntimeState;
        const activeTid = st.active_thread_id || "default";

        const rawMsgs = Array.isArray(data.messages) ? data.messages : [];
        const normMsgs = rawMsgs.map((m) => normalizeMessage(m, activeTid));
        const rawArts = assignArtifactVersions(
          Array.isArray(data.artifacts) ? (data.artifacts as ThreadArtifact[]) : []
        );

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
            personaSettings: (data.persona_settings as PersonaSettingsState) || {},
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
            activeArtifactByThread: {
              ...prev.activeArtifactByThread,
              [activeTid]: prev.activeArtifactByThread[activeTid] ?? rawArts[0] ?? null,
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

        // Honor deep-link URL query parameters (?route=studio|settings|memory|runs&thread=<id>)
        const params = new URLSearchParams(window.location.search);
        const urlRoute = params.get("route") || "";
        const urlThread = params.get("thread") || params.get("thread_id") || "";
        if (urlRoute || urlThread) {
          get().navigateRoute(urlRoute, urlThread || undefined);
        }
      } catch {
        set({ ready: true });
      }
    },

    resyncAfterReconnect: async () => {
      try {
        const [bootData] = await Promise.all([api.bootstrap(), get().refreshRuns()]);
        const activeTid = get().runtime.active_thread_id || "default";
        const rawApprovals = Array.isArray(bootData.active_approvals)
          ? bootData.active_approvals
          : bootData.active_approval
          ? [bootData.active_approval]
          : [];
        set((prev) => {
          const nextApprovals = { ...prev.approvalsByThread };
          for (const item of rawApprovals) {
            const card = normalizeApproval(item, activeTid);
            if (card) {
              const cardTid = card.thread_id || activeTid;
              nextApprovals[cardTid] = {
                ...card,
                after_message_count: (prev.messagesByThread[cardTid] || []).length,
              };
            }
          }
          return withSyncedActive({
            ...prev,
            approvalsByThread: nextApprovals,
          });
        });
      } catch {
        // ignore transient resync errors
      }
    },

    setWsConnected: (connected) => set({ wsConnected: connected }),

    setTheme: (theme) => {
      const clean = normalizeThemeId(theme);
      localStorage.setItem("kiri_theme", clean);
      document.documentElement.setAttribute("data-theme", clean);
      set({ theme: clean });
    },

    setNav: (nav, subTab) => {
      set((s) => ({
        nav,
        capabilitiesTab: subTab || s.capabilitiesTab,
        mobileRailOpen: false,
        unreadCelestiaCount: nav === "celestia" ? 0 : s.unreadCelestiaCount,
      }));
      if (nav === "runs") {
        void get().refreshRuns();
      } else if (nav === "capabilities") {
        void get().refreshAutomationsAndSkills();
        void get().refreshMcp();
      }
    },

    setCapabilitiesTab: (tab) => set({ capabilitiesTab: tab }),
    toggleRail: () => set((s) => ({ railCollapsed: !s.railCollapsed })),
    setMobileRailOpen: (open) => set({ mobileRailOpen: open }),

    setCanvasOpen: (open, mode) =>
      set((s) => ({
        canvasOpen: open,
        canvasMode: mode || s.canvasMode,
      })),

    setCanvasWidth: (width) => {
      const maxW = typeof window !== "undefined" ? Math.max(420, Math.floor(window.innerWidth * 0.65)) : 960;
      const clamped = Math.max(360, Math.min(maxW, Math.round(width)));
      try {
        localStorage.setItem("kiri_canvas_width", String(clamped));
      } catch {
        // ignore
      }
      set({ canvasWidth: clamped });
    },

    setCanvasMode: (mode) => set({ canvasMode: mode }),

    openArtifact: (art, mode) => {
      const tid = art.thread_id || get().runtime.active_thread_id || "default";
      const effMode = mode || defaultCanvasModeForArtifact(art);
      set((s) => {
        const curList = s.artifactsByThread[tid] || [];
        const exists = curList.some(
          (x) =>
            (x.id !== undefined && art.id !== undefined && x.id === art.id) ||
            (x.content === art.content && x.title === art.title)
        );
        const nextList = exists ? curList : assignArtifactVersions([art, ...curList]);
        const targetArt =
          nextList.find(
            (x) =>
              (x.id !== undefined && art.id !== undefined && x.id === art.id) ||
              (x.content === art.content && x.title === art.title)
          ) || art;
        return withSyncedActive({
          ...s,
          nav: "chat",
          artifactsByThread: { ...s.artifactsByThread, [tid]: nextList },
          activeArtifactByThread: { ...s.activeArtifactByThread, [tid]: targetArt },
          canvasOpen: true,
          canvasMode: effMode,
        });
      });
    },

    setCommandPaletteOpen: (open) => set({ commandPaletteOpen: open }),
    openSettingsModal: (tab = "general") => set({ settingsModalOpen: true, settingsTab: tab }),
    closeSettingsModal: () => set({ settingsModalOpen: false }),

    navigateRoute: (route, threadId) => {
      const r = String(route || "").trim().toLowerCase();
      if (threadId) {
        void get().selectThread(threadId);
      }
      if (r === "studio") {
        set({ settingsModalOpen: true, settingsTab: "companion" });
      } else if (r === "settings") {
        set({ settingsModalOpen: true, settingsTab: "general" });
      } else if (r === "providers" || r === "models") {
        set({ settingsModalOpen: true, settingsTab: "providers" });
      } else if (r === "voice") {
        set({ settingsModalOpen: true, settingsTab: "voice" });
      } else if (r === "memory" || r === "journal") {
        get().setNav("memory");
      } else if (r === "runs") {
        get().setNav("runs");
      } else if (r === "skills") {
        get().setNav("capabilities", "skills");
      } else if (r === "mcp") {
        get().setNav("capabilities", "mcp");
      } else if (r === "automations") {
        get().setNav("capabilities", "automations");
      } else if (r === "capabilities") {
        get().setNav("capabilities");
      } else if (r === "chat") {
        get().setNav("chat");
      }
    },

    setModelSelection: (provider, model) => set({ selectedProvider: provider, selectedModel: model }),
    setEffortSelection: (effort) => set({ selectedEffort: effort }),

    selectThread: async (threadId) => {
      const target = get().threads.find((t) => t.id === threadId);
      set((s) =>
        withSyncedActive({
          ...s,
          runtime: {
            ...s.runtime,
            active_thread_id: threadId,
            active_workspace_path: target?.workspace_path ?? s.runtime.active_workspace_path,
            trust_mode: target?.trust_mode ?? s.runtime.trust_mode,
          },
          nav: "chat",
          mobileRailOpen: false,
        })
      );
      try {
        const [, mRes, aRes] = await Promise.all([
          api.activateThread(threadId).catch(() => null),
          api.threadMessages(threadId),
          api.threadArtifacts(threadId),
        ]);
        const normMsgs = ((mRes.messages as unknown[]) || []).map((m) => normalizeMessage(m, threadId));
        const arts = assignArtifactVersions((aRes.artifacts as ThreadArtifact[]) || []);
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
            activeArtifactByThread: {
              ...s.activeArtifactByThread,
              [threadId]: s.activeArtifactByThread[threadId] ?? arts[0] ?? null,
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
            trust_mode: res.thread.trust_mode || s.runtime.trust_mode,
          },
          messagesByThread: { ...s.messagesByThread, [tid]: [] },
          artifactsByThread: { ...s.artifactsByThread, [tid]: [] },
          activeArtifactByThread: { ...s.activeArtifactByThread, [tid]: null },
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
        const nextActiveArt = { ...s.activeArtifactByThread };
        const nextStreaming = { ...s.streamingByThread };
        const nextStatus = { ...s.statusByThread };
        const nextTraces = { ...s.liveTracesByThread };
        const nextApprovals = { ...s.approvalsByThread };
        const nextSettled = { ...s.settledApprovalsByThread };
        const nextAnchors = { ...s.chatRunAnchorsByThread };
        const nextDismissed = { ...s.dismissedRunIdsByThread };
        const nextQueued = { ...s.queuedPromptsByThread };
        delete nextMsgs[threadId];
        delete nextArts[threadId];
        delete nextActiveArt[threadId];
        delete nextStreaming[threadId];
        delete nextStatus[threadId];
        delete nextTraces[threadId];
        delete nextApprovals[threadId];
        delete nextSettled[threadId];
        delete nextAnchors[threadId];
        delete nextDismissed[threadId];
        delete nextQueued[threadId];
        return {
          threads: sortThreads(listRes.threads || []),
          messagesByThread: nextMsgs,
          artifactsByThread: nextArts,
          activeArtifactByThread: nextActiveArt,
          streamingByThread: nextStreaming,
          statusByThread: nextStatus,
          liveTracesByThread: nextTraces,
          approvalsByThread: nextApprovals,
          settledApprovalsByThread: nextSettled,
          chatRunAnchorsByThread: nextAnchors,
          dismissedRunIdsByThread: nextDismissed,
          queuedPromptsByThread: nextQueued,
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
          todosByThread: { ...s.todosByThread, [tid]: [] },
        })
      );
    },

    rewindAndSend: async (keepCount, payload) => {
      const tid = get().runtime.active_thread_id || "default";
      const safeKeep = Math.max(0, keepCount);
      set((s) =>
        withSyncedActive({
          ...s,
          messagesByThread: {
            ...s.messagesByThread,
            [tid]: (s.messagesByThread[tid] || []).slice(0, safeKeep),
          },
          chatRunAnchorsByThread: {
            ...s.chatRunAnchorsByThread,
            [tid]: (s.chatRunAnchorsByThread[tid] || []).filter((a) => a.afterMessageCount <= safeKeep),
          },
          settledApprovalsByThread: {
            ...s.settledApprovalsByThread,
            [tid]: (s.settledApprovalsByThread[tid] || []).filter(
              (a) => (a.after_message_count ?? 0) <= safeKeep
            ),
          },
        })
      );
      try {
        await api.truncateThread(tid, safeKeep);
      } catch {
        // fallback to optimistic rewind if offline
      }
      await get().sendMessage(payload);
    },

    branchThreadFrom: async (upToCount, title) => {
      const srcTid = get().runtime.active_thread_id || "default";
      const res = await api.branchThread(srcTid, { up_to_count: upToCount, title });
      const listRes = await api.listThreads();
      const newTid = res.thread.id;
      const normMsgs = ((res.messages as unknown[]) || []).map((m) => normalizeMessage(m, newTid));
      set((s) =>
        withSyncedActive({
          ...s,
          threads: sortThreads(listRes.threads || [res.thread, ...s.threads]),
          runtime: {
            ...s.runtime,
            active_thread_id: newTid,
            active_workspace_path: res.thread.workspace_path || s.runtime.active_workspace_path,
            trust_mode: res.thread.trust_mode || s.runtime.trust_mode,
          },
          messagesByThread: { ...s.messagesByThread, [newTid]: normMsgs },
          artifactsByThread: { ...s.artifactsByThread, [newTid]: [] },
          nav: "chat",
        })
      );
    },

    setTrustMode: async (mode) => {
      const tid = get().runtime.active_thread_id || "default";
      await api.setTrustMode(mode, tid);
      set((s) => ({
        runtime: { ...s.runtime, trust_mode: mode },
        threads: s.threads.map((t) => (t.id === tid ? { ...t, trust_mode: mode } : t)),
      }));
    },

    cycleTrustMode: async () => {
      const order: TrustMode[] = ["plan", "supervised", "full_auto"];
      const cur = get().runtime.trust_mode;
      const next = order[(order.indexOf(cur) + 1) % order.length];
      await get().setTrustMode(next);
    },

    setDndMode: async (enabled) => {
      await api.setDndMode(enabled);
      set((s) => ({ runtime: { ...s.runtime, dnd_mode: enabled } }));
    },

    setOverlayCompact: async (compact) => {
      await api.setOverlayCompact(compact);
      set((s) => ({ runtime: { ...s.runtime, compact_overlay_mode: compact } }));
    },

    enqueuePrompt: (payload) => {
      const tid = get().runtime.active_thread_id || "default";
      const item: QueuedPrompt = {
        id: `qp_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
        text: payload.text,
        include_vision: payload.include_vision,
        attachments: payload.attachments,
        context_refs: payload.context_refs,
      };
      set((s) =>
        withSyncedActive({
          ...s,
          queuedPromptsByThread: {
            ...s.queuedPromptsByThread,
            [tid]: [...(s.queuedPromptsByThread[tid] || []), item],
          },
        })
      );
    },

    removeQueuedPrompt: (promptId, threadId) => {
      const tid = threadId || get().runtime.active_thread_id || "default";
      set((s) =>
        withSyncedActive({
          ...s,
          queuedPromptsByThread: {
            ...s.queuedPromptsByThread,
            [tid]: (s.queuedPromptsByThread[tid] || []).filter((p) => p.id !== promptId),
          },
        })
      );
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
      const trimmedPrompt = effectiveText.trim();
      let optimisticShadeMeta: ShadeMessageMeta | null = null;
      if (/^\/decree(?:\s|$)/i.test(trimmedPrompt)) {
        optimisticShadeMeta = {
          entity_id: "heavenly_principles",
          shade_id: "heavenly_principles",
          name: "The Heavenly Principles",
          title: "Sovereign Meta-Governor",
          accent: "#eab308",
          medallion_url: "/entities/heavenly_principles.png",
          sigil_id: "solar_crown",
          mood_state: "sovereign_pride",
          status: "active",
          tier: "deep",
          mode: "decree",
          is_decree: true,
        };
      } else {
        const lm = /^@(logos|asmoday|istaroth|naberius|ronova|reason|space|time|life|death)\b/i.exec(trimmedPrompt);
        if (lm) {
          const aliasMap: Record<string, { id: string; name: string; title: string; accent: string; img: string; sigil: string }> = {
            logos: { id: "reason", name: "Logos", title: "Shade of Reason", accent: "#60a5fa", img: "/entities/logos.png", sigil: "tesseract_prism" },
            reason: { id: "reason", name: "Logos", title: "Shade of Reason", accent: "#60a5fa", img: "/entities/logos.png", sigil: "tesseract_prism" },
            asmoday: { id: "space", name: "Asmoday", title: "Shade of Space", accent: "#f97316", img: "/entities/asmoday.png", sigil: "rift_cubes" },
            space: { id: "space", name: "Asmoday", title: "Shade of Space", accent: "#f97316", img: "/entities/asmoday.png", sigil: "rift_cubes" },
            istaroth: { id: "time", name: "Istaroth", title: "Shade of Time", accent: "#a78bfa", img: "/entities/istaroth.png", sigil: "astrolabe_dial" },
            time: { id: "time", name: "Istaroth", title: "Shade of Time", accent: "#a78bfa", img: "/entities/istaroth.png", sigil: "astrolabe_dial" },
            naberius: { id: "life", name: "Naberius", title: "Shade of Life", accent: "#34d399", img: "/entities/naberius.png", sigil: "alchemical_chalice" },
            life: { id: "life", name: "Naberius", title: "Shade of Life", accent: "#34d399", img: "/entities/naberius.png", sigil: "alchemical_chalice" },
            ronova: { id: "death", name: "Ronova", title: "Shade of Death", accent: "#f43f5e", img: "/entities/ronova.png", sigil: "eclipse_eye" },
            death: { id: "death", name: "Ronova", title: "Shade of Death", accent: "#f43f5e", img: "/entities/ronova.png", sigil: "eclipse_eye" },
          };
          const meta = aliasMap[lm[1].toLowerCase()];
          if (meta) {
            optimisticShadeMeta = {
              entity_id: meta.id,
              shade_id: meta.id,
              name: meta.name,
              title: meta.title,
              accent: meta.accent,
              medallion_url: meta.img,
              sigil_id: meta.sigil,
              mood_state: "focused",
              status: "active",
              tier: "agent",
              mode: "solo",
            };
          }
        }
      }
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
          pendingShadeMetaByThread: { ...prev.pendingShadeMetaByThread, [tid]: optimisticShadeMeta },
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
      delete pendingStreamBuffers[tid];
      set((s) =>
        withSyncedActive({
          ...s,
          statusByThread: { ...s.statusByThread, [tid]: "Stopping..." },
          queuedPromptsByThread: { ...s.queuedPromptsByThread, [tid]: [] },
        })
      );
      try {
        const res = await api.cancelChat(tid);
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

      if (t === "workbench_navigate") {
        get().navigateRoute(
          String(msg.route || ""),
          msg.thread_id ? String(msg.thread_id) : undefined
        );
        return;
      }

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
        delete pendingStreamBuffers[msgTid];
        const streamId = String(msg.stream_id || `stream_${Date.now()}`);
        const incSm =
          msg.shade_meta && typeof msg.shade_meta === "object" && !Array.isArray(msg.shade_meta)
            ? (msg.shade_meta as ShadeMessageMeta)
            : undefined;
        set((s) =>
          withSyncedActive({
            ...s,
            streamingByThread: {
              ...s.streamingByThread,
              [msgTid]: {
                streamId,
                text: "",
                thinking: "",
                shade_meta: incSm ?? s.pendingShadeMetaByThread[msgTid] ?? undefined,
              },
            },
            statusByThread: { ...s.statusByThread, [msgTid]: "" },
          })
        );
      } else if (t === "chat_stream_delta") {
        const delta = String(msg.delta || "");
        if (!delta) return;
        const streamId = String(msg.stream_id || "stream");
        const curBuf = pendingStreamBuffers[msgTid];
        if (curBuf) {
          curBuf.textDelta += delta;
          if (!curBuf.streamId) curBuf.streamId = streamId;
        } else {
          pendingStreamBuffers[msgTid] = { streamId, textDelta: delta, thinkingDelta: "" };
        }
        scheduleStreamFlush();
      } else if (t === "chat_stream_thinking" || t === "chat.stream.thinking") {
        const delta = String(msg.delta ?? msg.thinking ?? "");
        if (!delta) return;
        const streamId = String(msg.stream_id || "stream");
        const curBuf = pendingStreamBuffers[msgTid];
        if (curBuf) {
          curBuf.thinkingDelta += delta;
          if (!curBuf.streamId) curBuf.streamId = streamId;
        } else {
          pendingStreamBuffers[msgTid] = { streamId, textDelta: "", thinkingDelta: delta };
        }
        scheduleStreamFlush();
      } else if (t === "chat_stream_end") {
        flushPendingStreamBuffers(msgTid);
        const wasCancelled = Boolean(msg.cancelled);
        set((s) => {
          const cur = s.streamingByThread[msgTid];
          const streamId = String(msg.stream_id || cur?.streamId || `stream_${Date.now()}`);
          const finalText = String(msg.text || cur?.text || "");
          const finalThinking = String(msg.thinking || cur?.thinking || msg.subvocal || "");
          const traces = s.liveTracesByThread[msgTid] || [];
          const existingMsgs = s.messagesByThread[msgTid] || [];

          const shouldAppend = Boolean(finalText) || (wasCancelled && traces.length > 0);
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
              thinking: finalThinking || undefined,
              cancelled: wasCancelled,
              tool_traces: traces,
              shade_meta:
                (msg.shade_meta && typeof msg.shade_meta === "object" && !Array.isArray(msg.shade_meta)
                  ? (msg.shade_meta as ShadeMessageMeta)
                  : undefined) ?? cur?.shade_meta ?? s.pendingShadeMetaByThread[msgTid] ?? undefined,
              created_at: new Date().toISOString(),
            };
            if (existingIdx >= 0) {
              nextMsgs = [...existingMsgs];
              nextMsgs[existingIdx] = {
                ...nextMsgs[existingIdx],
                ...built,
                shade_meta: built.shade_meta ?? nextMsgs[existingIdx].shade_meta,
              };
            } else {
              nextMsgs = [...existingMsgs, built];
            }
          }

          return withSyncedActive({
            ...s,
            streamingByThread: { ...s.streamingByThread, [msgTid]: null },
            statusByThread: { ...s.statusByThread, [msgTid]: "" },
            liveTracesByThread: { ...s.liveTracesByThread, [msgTid]: [] },
            todosByThread: { ...s.todosByThread, [msgTid]: [] },
            messagesByThread: { ...s.messagesByThread, [msgTid]: nextMsgs },
            pendingShadeMetaByThread: { ...s.pendingShadeMetaByThread, [msgTid]: null },
          });
        });

        if (!wasCancelled) {
          maybeDrainQueuedPrompt(msgTid);
        }
      } else if (t === "chat_message") {
        flushPendingStreamBuffers(msgTid);
        const incoming = normalizeMessage(msg, msgTid);
        if (!incoming.content) return;

        let shouldDrainQueue = false;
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
                thinking: incoming.thinking || prev.thinking || incoming.subvocal || prev.subvocal,
              };
              return withSyncedActive({
                ...s,
                statusByThread: { ...s.statusByThread, [msgTid]: "" },
                messagesByThread: { ...s.messagesByThread, [msgTid]: nextMsgs },
              });
            }
          }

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
              thinking: incoming.thinking || last.thinking || incoming.subvocal || last.subvocal,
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
          shouldDrainQueue = !activeStream || clearsStream;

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

        if (shouldDrainQueue) {
          maybeDrainQueuedPrompt(msgTid);
        }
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
            todosByThread: { ...s.todosByThread, [msgTid]: [] },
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
        set((s) => {
          const versioned = assignArtifactVersions([art, ...(s.artifactsByThread[tid] || [])]);
          const newest = versioned[0] || art;
          const isActiveThread = tid === (s.runtime.active_thread_id || "default");
          return withSyncedActive({
            ...s,
            artifactsByThread: {
              ...s.artifactsByThread,
              [tid]: versioned,
            },
            activeArtifactByThread: {
              ...s.activeArtifactByThread,
              [tid]: newest,
            },
            ...(isActiveThread
              ? {
                  canvasOpen: true,
                  canvasMode: defaultCanvasModeForArtifact(newest),
                }
              : {}),
          });
        });
      } else if ((t === "subagent_update" || t === "subagent_progress") && (msg.subagent || msg.id)) {
        const sub = (msg.subagent ? msg.subagent : msg) as SubagentInfo;
        const tid = sub.thread_id || (msg.thread_id ? String(msg.thread_id) : undefined);
        const normSub: SubagentInfo = { ...sub, thread_id: tid };
        set((s) => {
          const prev = s.subagents.find((x) => x.id === normSub.id);
          const mergedSub: SubagentInfo = prev ? { ...prev, ...normSub } : normSub;
          const others = s.subagents.filter((x) => x.id !== mergedSub.id);
          const active = isSubagentActive(mergedSub);
          const dismissed = tid ? s.dismissedRunIdsByThread[tid] || [] : [];
          const nextDismissed = active ? undismissRun(s.dismissedRunIdsByThread, tid, mergedSub.id) : s.dismissedRunIdsByThread;
          const shouldAnchor = Boolean(tid) && (active || !dismissed.includes(mergedSub.id));
          return {
            subagents: [mergedSub, ...others],
            dismissedRunIdsByThread: nextDismissed,
            chatRunAnchorsByThread: shouldAnchor
              ? anchorRunToThread(
                  s.chatRunAnchorsByThread,
                  tid,
                  mergedSub.id,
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
            changed_files: Array.isArray(msg.changed_files)
              ? (msg.changed_files as string[])
              : prev.changed_files,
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
      } else if (t === "project_run_diff" || t === "project.run.diff") {
        const runId = msg.run_id ?? msg.id;
        if (runId !== undefined && runId !== null && msg.diff) {
          set((s) => ({
            runDiffsByKey: { ...s.runDiffsByKey, [`proj:${runId}`]: String(msg.diff) },
          }));
        }
      } else if (t === "rsi_run_diff" || t === "rsi.run.diff") {
        const runId = msg.run_id ?? msg.id;
        if (runId !== undefined && runId !== null && msg.diff) {
          set((s) => ({
            runDiffsByKey: { ...s.runDiffsByKey, [`rsi:${runId}`]: String(msg.diff) },
          }));
        }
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
      } else if (t === "worker_job_update" || t === "worker_job_progress") {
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
        set((s) =>
          withSyncedActive({
            ...s,
            todosByThread: {
              ...s.todosByThread,
              [msgTid]: items,
            },
          })
        );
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
                  trust_mode:
                    msg.trust_mode !== undefined
                      ? (msg.trust_mode as TrustMode)
                      : th.trust_mode,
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
          ...(typeof msg.transcript === "string" ? { voiceTranscript: msg.transcript } : {}),
        });
      }
    },

    setTerminalOpen: (open) => set({ terminalOpen: open }),
    toggleTerminal: () => set((s) => ({ terminalOpen: !s.terminalOpen })),
    setVoiceOrbOpen: (open) => set({ voiceOrbOpen: open }),
    setRailTab: (t) => set({ railTab: t }),

    refreshTeams: async () => {
      try {
        const res = await api.listTeams();
        if (Array.isArray(res.runs)) {
          set({ teamRuns: res.runs });
        }
      } catch {
        // ignore if standalone without team engine
      }
    },

    refreshWorkflows: async () => {
      try {
        const res = await api.listWorkflows();
        set({
          workflows: Array.isArray(res.workflows) ? res.workflows : [],
          workflowRuns: Array.isArray(res.runs) ? res.runs : [],
        });
      } catch {
        // ignore if standalone without workflow engine
      }
    },

    setSelectedVoicePreset: (id) => set({ selectedVoicePreset: id }),

    refreshVoicePresets: async () => {
      try {
        const res = await api.voicePresets();
        if (Array.isArray(res.presets)) {
          set({ voicePresets: res.presets });
        }
      } catch {
        // ignore
      }
    },

    injectComposerPrompt: (text) =>
      set((s) => ({
        nav: "chat",
        composerInjectedText: text,
        composerDraftNonce: s.composerDraftNonce + 1,
      })),

    injectComposerRef: (ref) =>
      set((s) => ({
        nav: "chat",
        composerInjectedRef: ref,
        composerDraftNonce: s.composerDraftNonce + 1,
      })),

    updateActiveArtifactContent: (content) =>
      set((s) => {
        const tid = s.runtime.active_thread_id || "default";
        const cur = s.activeArtifactByThread[tid] ?? s.activeArtifact;
        if (!cur) return s;
        const updated: ThreadArtifact = { ...cur, content };
        const existing = s.artifactsByThread[tid] || [];
        const nextList = existing.map((a) =>
          (cur.id !== undefined && a.id === cur.id) || (cur.file_path && a.file_path === cur.file_path)
            ? updated
            : a
        );
        return withSyncedActive({
          ...s,
          artifactsByThread: { ...s.artifactsByThread, [tid]: nextList },
          activeArtifactByThread: { ...s.activeArtifactByThread, [tid]: updated },
        });
      }),

    handleV6Event: (msg) => {
      const topic = String(msg.type || "");
      const payload = (msg.payload || {}) as Record<string, unknown>;
      if (topic === "indexer.progress") {
        const detail = String(payload.message || payload.status || payload.file || "Indexing workspace...");
        set((s) => ({ v6Progress: { ...s.v6Progress, indexer: detail } }));
      } else if (topic === "research.progress") {
        const detail = String(payload.message || payload.stage || "Researching...");
        set((s) => ({ v6Progress: { ...s.v6Progress, research: detail } }));
      } else if (topic === "computer_use.step") {
        const detail = String(payload.thought || payload.action || `Step ${payload.step ?? ""}`);
        set((s) => ({ v6Progress: { ...s.v6Progress, computerUse: detail } }));
      } else if (topic.startsWith("team.")) {
        void get().refreshTeams();
      } else if (topic.startsWith("workflow.")) {
        void get().refreshWorkflows();
      } else if (topic.startsWith("mission.")) {
        void get().refreshMissions();
      } else if (topic.startsWith("forge.")) {
        void get().refreshForgedTools();
      } else if (topic.startsWith("checkpoint.")) {
        void get().refreshCheckpoints();
      } else if (topic.startsWith("miniapp.")) {
        void get().refreshMiniApps();
      } else if (topic.startsWith("planner.")) {
        void get().refreshGoalPlans();
      } else if (topic === "celestia.shade.decree_started") {
        set({
          activeDecree: {
            decree_id: String(payload.decree_id || ""),
            goal: String(payload.goal || ""),
            pipeline: Array.isArray(payload.pipeline) ? (payload.pipeline as string[]) : [],
            stages: [],
            running: true,
          },
        });
      } else if (topic === "celestia.shade.decree_stage") {
        set((s) => {
          const cur = s.activeDecree;
          if (!cur || cur.decree_id !== String(payload.decree_id || "")) return s;
          const stage = {
            stage_index: Number(payload.stage_index ?? cur.stages.length),
            shade_id: String(payload.shade_id || ""),
            actor: String(payload.actor || ""),
            name: String(payload.name || ""),
            mood_state: String(payload.mood_state || "focused"),
            stance: payload.stance ? String(payload.stance) : undefined,
            exiled_takeover: Boolean(payload.exiled_takeover),
            text: String(payload.text || ""),
            tool_calls: Number(payload.tool_calls || 0),
          };
          return { activeDecree: { ...cur, stages: [...cur.stages, stage] } };
        });
      } else if (topic === "celestia.shade.decree_complete") {
        set((s) => {
          const cur = s.activeDecree;
          return {
            activeDecree: {
              decree_id: String(payload.decree_id || cur?.decree_id || ""),
              goal: String(payload.goal || cur?.goal || ""),
              pipeline: Array.isArray(payload.participating_shades)
                ? (payload.participating_shades as string[])
                : cur?.pipeline || [],
              stages: Array.isArray(payload.stages)
                ? (payload.stages as ActiveDecreeState["stages"])
                : cur?.stages || [],
              verdict: String(payload.verdict || ""),
              running: false,
            },
          };
        });
      } else if (topic === "celestia.edict.issued") {
        const edict = (payload.edict || {}) as Record<string, unknown>;
        const tid = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
        set((s) => ({
          celestiaVersion: s.celestiaVersion + 1,
          unreadCelestiaCount: s.nav === "celestia" ? 0 : s.unreadCelestiaCount + 1,
          celestiaToasts: [
            ...s.celestiaToasts.slice(-2),
            {
              id: tid,
              title: "Heavenly Edict Issued",
              body: String(edict.proclamation || "Tribunal action recorded.").slice(0, 140),
              accent: "#eab308",
              entity_id: String(edict.shade_id || "heavenly_principles"),
              action_label: "View Throne",
              target_tab: "throne",
              shade_id: edict.shade_id ? String(edict.shade_id) : undefined,
            },
          ],
        }));
        window.setTimeout(() => get().dismissCelestiaToast(tid), 4500);
      } else if (topic === "celestia.oversight.misuse_detected") {
        const tid = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
        set((s) => ({
          celestiaVersion: s.celestiaVersion + 1,
          unreadCelestiaCount: s.nav === "celestia" ? 0 : s.unreadCelestiaCount + 1,
          celestiaToasts: [
            ...s.celestiaToasts.slice(-2),
            {
              id: tid,
              title: "Sovereign Oversight Alert",
              body: `${String(payload.offending_shade_id || "Shade")} disciplined (${String(payload.discipline_action || "audit")}) — peer remediation dispatched.`,
              accent: "#f43f5e",
              entity_id: "heavenly_principles",
              action_label: "Inspect",
              target_tab: "throne",
              shade_id: payload.offending_shade_id ? String(payload.offending_shade_id) : undefined,
            },
          ],
        }));
        window.setTimeout(() => get().dismissCelestiaToast(tid), 5500);
      } else if (topic === "celestia.oversight.remediation_completed") {
        const tid = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
        set((s) => ({
          celestiaVersion: s.celestiaVersion + 1,
          celestiaToasts: [
            ...s.celestiaToasts.slice(-2),
            {
              id: tid,
              title: "Peer Remediation Complete",
              body: String(payload.verdict || "Remediation directive finished.").slice(0, 120),
              accent: "#34d399",
              entity_id: "heavenly_principles",
              action_label: "View Throne",
              target_tab: "throne",
            },
          ],
        }));
        window.setTimeout(() => get().dismissCelestiaToast(tid), 4500);
      } else if (
        topic.startsWith("celestia.oversight.") ||
        topic.startsWith("celestia.autonomy.") ||
        topic.startsWith("celestia.blackboard.")
      ) {
        set((s) => ({ celestiaVersion: s.celestiaVersion + 1 }));
      } else if (topic === "celestia.meeting.turn") {
        const mid = String(payload.meeting_id || "");
        if (mid) {
          const turn: MeetingTurn = {
            round: Number(payload.round || 1),
            ts: new Date().toISOString(),
            speaker_id: String(payload.speaker_id || "reason"),
            mood_state: String(payload.mood_state || "focused"),
            tier: String(payload.tier || "nano"),
            text: String(payload.text || ""),
          };
          set((s) => ({
            liveMeetingTranscript: {
              ...s.liveMeetingTranscript,
              [mid]: [...(s.liveMeetingTranscript[mid] || []), turn],
            },
          }));
        }
      } else if (topic === "celestia.meeting.closed") {
        const mid = String(payload.meeting_id || "");
        const hasAccord = Boolean(payload.accord);
        const tid = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
        set((s) => ({
          celestiaVersion: s.celestiaVersion + 1,
          unreadCelestiaCount: s.nav === "celestia" ? 0 : s.unreadCelestiaCount + 1,
          celestiaToasts: [
            ...s.celestiaToasts.slice(-2),
            {
              id: tid,
              title: hasAccord ? "Conclave Accord Ready" : "Shade Conclave Closed",
              body: String(payload.topic || `Meeting ${mid} recorded.`).slice(0, 120),
              accent: "#eab308",
              entity_id: "heavenly_principles",
              action_label: hasAccord ? "Step In" : "Open Conclave",
              target_tab: "conclaves",
              meeting_id: mid,
            },
          ],
        }));
        window.setTimeout(() => get().dismissCelestiaToast(tid), 4500);
      }
    },

    setCouncilMode: (enabled) => set({ councilMode: enabled, ...(enabled ? { celestiaMode: false } : {}) }),
    setCelestiaMode: (enabled) => set({ celestiaMode: enabled, ...(enabled ? { councilMode: false } : {}) }),
    setCelestiaTab: (t) => set({ celestiaTab: t }),
    openCelestiaTab: (tab, shadeFilter, meetingId) =>
      set((s) => ({
        nav: "celestia",
        celestiaTab: tab,
        celestiaShadeFilter: shadeFilter !== undefined ? shadeFilter : s.celestiaShadeFilter,
        selectedMeetingId: meetingId !== undefined ? meetingId : s.selectedMeetingId,
        unreadCelestiaCount: 0,
        mobileRailOpen: false,
      })),
    setCelestiaShadeFilter: (shadeId) => set({ celestiaShadeFilter: shadeId }),
    setSelectedMeetingId: (meetingId) => set({ selectedMeetingId: meetingId }),
    dismissCelestiaToast: (id) =>
      set((s) => ({ celestiaToasts: s.celestiaToasts.filter((t) => t.id !== id) })),
    clearUnreadCelestia: () => set({ unreadCelestiaCount: 0 }),

    refreshMissions: async () => {
      try {
        const res = await api.listMissions();
        set({
          missions: Array.isArray(res.missions) ? res.missions : [],
          missionFindings: Array.isArray(res.findings) ? res.findings : [],
        });
      } catch {
        // ignore
      }
    },

    refreshForgedTools: async () => {
      try {
        const res = await api.listForgedTools();
        set({ forgedTools: Array.isArray(res.tools) ? res.tools : [] });
      } catch {
        // ignore
      }
    },

    refreshCheckpoints: async () => {
      try {
        const ws = get().runtime.active_workspace_path || "";
        const res = await api.listCheckpoints(ws);
        set({ checkpoints: Array.isArray(res.checkpoints) ? res.checkpoints : [] });
      } catch {
        // ignore
      }
    },

    appendLocalMessages: (msgs, threadId) =>
      set((s) => {
        const tid = threadId || s.runtime.active_thread_id || "default";
        const prev = s.messagesByThread[tid] || [];
        return withSyncedActive({
          ...s,
          messagesByThread: {
            ...s.messagesByThread,
            [tid]: [...prev, ...msgs],
          },
        });
      }),

    refreshMiniApps: async () => {
      try {
        const res = await api.listApps();
        set({ miniApps: Array.isArray(res.apps) ? res.apps : [] });
      } catch {
        // ignore
      }
    },

    refreshGoalPlans: async () => {
      try {
        const res = await api.listPlans();
        set({ goalPlans: Array.isArray(res.plans) ? res.plans : [] });
      } catch {
        // ignore
      }
    },
  };
});
