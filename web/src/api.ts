import type {
  ArenaRunResult,
  AttachmentMeta,
  AutomationItem,
  CelestiaJobSnapshot,
  CelestiaTreeRun,
  CheckpointInfo,
  ChronicleEvent,
  CommandCenterOverview,
  CouncilResult,
  EvolverStatus,
  ExperienceFix,
  ExperiencePlaybook,
  ForesightPrediction,
  ForesightWeight,
  ForgedToolInfo,
  GoalPlan,
  GraphSnapshot,
  KnowledgeFolder,
  KnowledgeSearchHit,
  KnowledgeStatus,
  MeetingRecord,
  MemoryRecordItem,
  MergeQueueState,
  MiniAppInfo,
  MissionFinding,
  MissionInfo,
  OpenLoopItem,
  OuroborosOverview,
  ProjectRunInfo,
  RecallSnapshot,
  RecallSummary,
  RemoteBridgeInfo,
  RsiBacklogItem,
  RsiCampaignInfo,
  RsiRunInfo,
  ShadeMessageMeta,
  ShadesStatusResponse,
  ShellJobInfo,
  SkillItem,
  SubagentInfo,
  TeamBoardMessage,
  TeamRunInfo,
  TelemetryAnalytics,
  ThreadSearchHit,
  ThreadSummary,
  TokenSavingsStats,
  TrustMode,
  VoicePresetInfo,
  WorkerJobInfo,
  WorkflowDef,
  WorkflowRunInfo,
  WorkspaceTreeEntry,
} from "./types";

export interface ReqOpts {
  signal?: AbortSignal;
  timeoutMs?: number;
}

async function req<T>(path: string, init?: RequestInit & ReqOpts): Promise<T> {
  const headers: Record<string, string> = {};
  if (init?.body !== undefined && !(init.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }
  const method = String(init?.method || "GET").toUpperCase();
  const defaultTimeout = method === "GET" || method === "PATCH" || method === "DELETE" ? 20_000 : 450_000;
  const timeoutMs = init?.timeoutMs ?? defaultTimeout;

  const ctrl = new AbortController();
  let timedOut = false;
  let timer: number | null = null;
  const extSig = init?.signal;
  const onExtAbort = () => ctrl.abort(extSig?.reason);
  if (extSig) {
    if (extSig.aborted) {
      ctrl.abort(extSig.reason);
    } else {
      extSig.addEventListener("abort", onExtAbort, { once: true });
    }
  }
  if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
    timer = window.setTimeout(() => {
      timedOut = true;
      ctrl.abort(new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`));
    }, timeoutMs);
  }

  try {
    const { timeoutMs: _omitTimeout, signal: _omitSignal, ...fetchInit } = init || {};
    const res = await fetch(path, {
      ...fetchInit,
      signal: ctrl.signal,
      headers: { ...headers, ...((init?.headers as Record<string, string>) || {}) },
    });
    if (!res.ok) {
      const txt = await res.text().catch(() => "");
      let msg = txt || res.statusText;
      try {
        const parsed = JSON.parse(txt) as { error?: string };
        if (parsed?.error) msg = parsed.error;
      } catch {
        // keep raw message
      }
      throw new Error(`HTTP ${res.status}: ${msg}`);
    }
    return (await res.json()) as T;
  } catch (err) {
    if (timedOut) {
      throw new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
    }
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new Error("Request cancelled");
    }
    throw err;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
    if (extSig) extSig.removeEventListener("abort", onExtAbort);
  }
}

export interface RunsResponse {
  ok: boolean;
  subagents: SubagentInfo[];
  project_runs: ProjectRunInfo[];
  shell_jobs: ShellJobInfo[];
  worker_jobs: WorkerJobInfo[];
  rsi_runs: RsiRunInfo[];
  rsi_campaigns?: RsiCampaignInfo[];
  rsi_backlog?: RsiBacklogItem[];
  merge_queue?: MergeQueueState;
}

export interface CancelRunResponse {
  ok: boolean;
  run_id?: string;
  cancelled?: boolean;
  status?: string;
  conflict?: boolean;
  error?: string;
}

export interface ShellLogsResponse {
  ok: boolean;
  task_id: string;
  command: string;
  status: string;
  pid?: number | null;
  returncode?: number | null;
  stdout: string;
  stderr: string;
}

export interface ProjectRunLogsResponse {
  ok: boolean;
  run_id: number;
  slug?: string;
  status?: string;
  steps?: string[];
  response?: string;
  error?: string;
  changed_files?: string[];
  duration_s?: number;
}

export interface RunDiffResponse {
  ok: boolean;
  run_id: number;
  status?: string;
  diff?: string;
  diff_stat?: string;
  changed_files?: string[];
  transcript?: Array<Record<string, unknown>>;
}

export interface GitStatusResponse {
  ok: boolean;
  workspace?: string;
  branch: string;
  target_branch: string;
  on_target_branch: boolean;
  has_origin: boolean;
  head_sha: string;
  dirty_count: number;
  dirty_files: string[];
  skipped_sensitive: string[];
  ahead_count: number;
  behind_count: number;
  can_push: boolean;
  error?: string;
}

export interface GitDiffResponse {
  ok: boolean;
  workspace?: string;
  branch?: string;
  file?: string;
  diff: string;
  error?: string;
}

export interface GitPushResponse {
  ok: boolean;
  branch?: string;
  committed?: boolean;
  commit_sha?: string;
  commit_message?: string;
  pushed?: boolean;
  already_up_to_date?: boolean;
  staged_count?: number;
  staged_files?: string[];
  skipped_sensitive?: string[];
  ahead_before?: number;
  message?: string;
  error?: string;
}

export interface WorkspaceFileResponse {
  ok: boolean;
  exists: boolean;
  workspace: string;
  path: string;
  rel_path: string;
  content: string;
  error?: string;
}

export const api = {
  bootstrap: () => req<Record<string, unknown>>("/api/bootstrap"),

  listThreads: () => req<{ ok: boolean; threads: ThreadSummary[] }>("/api/threads"),
  searchThreads: (q: string) =>
    req<{ ok: boolean; results: ThreadSearchHit[] }>(`/api/threads/search?q=${encodeURIComponent(q)}`),
  createThread: (payload: { title?: string; workspace_path?: string; trust_mode?: TrustMode }) =>
    req<{ ok: boolean; thread: ThreadSummary }>("/api/threads", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  activateThread: (id: string) =>
    req<{ ok: boolean; thread_id: string; thread?: ThreadSummary | null }>(
      `/api/threads/${encodeURIComponent(id)}/activate`,
      { method: "POST", body: JSON.stringify({}) }
    ),
  updateThread: (id: string, patch: Partial<ThreadSummary>) =>
    req<{ ok: boolean; thread: ThreadSummary }>(`/api/threads/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteThread: (id: string) =>
    req<{ ok: boolean }>(`/api/threads/${encodeURIComponent(id)}`, { method: "DELETE" }),
  truncateThread: (id: string, keep_count: number) =>
    req<{ ok: boolean; thread_id: string; kept: number; messages: unknown[] }>(
      `/api/threads/${encodeURIComponent(id)}/truncate`,
      { method: "POST", body: JSON.stringify({ keep_count }) }
    ),
  branchThread: (id: string, payload: { up_to_count?: number; title?: string } = {}) =>
    req<{ ok: boolean; thread: ThreadSummary; messages: unknown[] }>(
      `/api/threads/${encodeURIComponent(id)}/branch`,
      { method: "POST", body: JSON.stringify(payload) }
    ),
  clearThread: (id: string) =>
    req<{ ok: boolean; thread_id?: string; deleted?: number }>(
      `/api/threads/${encodeURIComponent(id)}/clear`,
      { method: "POST", body: JSON.stringify({}) }
    ),
  threadMessages: (id: string) =>
    req<{ ok: boolean; messages: unknown[] }>(`/api/threads/${encodeURIComponent(id)}/messages`),
  threadArtifacts: (id: string) =>
    req<{ ok: boolean; artifacts: unknown[] }>(`/api/threads/${encodeURIComponent(id)}/artifacts`),

  sendChat: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; thread_id: string }>("/api/chat/send", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelChat: (thread_id: string) =>
    req<{ ok: boolean; cancelled?: boolean; thread_id?: string }>("/api/chat/cancel", {
      method: "POST",
      body: JSON.stringify({ thread_id }),
    }),
  revertTurnChanges: (thread_id: string, turn_id: string) =>
    req<{ ok: boolean; restored?: string[]; deleted?: string[]; error?: string }>("/api/chat/turn-changes/revert", {
      method: "POST",
      body: JSON.stringify({ thread_id, turn_id }),
    }),
  uploadAttachments: async (
    threadId: string,
    files: File[]
  ): Promise<{ ok: boolean; attachments: AttachmentMeta[]; error?: string }> => {
    const fd = new FormData();
    fd.append("thread_id", threadId || "default");
    for (const file of files) {
      fd.append("files", file, file.name);
    }
    const res = await fetch("/api/chat/upload", {
      method: "POST",
      body: fd,
    });
    if (!res.ok) {
      const txt = await res.text().catch(() => "");
      let msg = txt || res.statusText;
      try {
        const parsed = JSON.parse(txt) as { error?: string };
        if (parsed.error) msg = parsed.error;
      } catch {
        // use raw text
      }
      throw new Error(`Upload failed (${res.status}): ${msg}`);
    }
    return (await res.json()) as { ok: boolean; attachments: AttachmentMeta[]; error?: string };
  },
  visionCapture: (thread_id: string, scope: "screen" | "window" = "screen") =>
    req<{ ok: boolean; thread_id: string; attachment: AttachmentMeta }>("/api/vision/capture", {
      method: "POST",
      body: JSON.stringify({ thread_id, scope }),
    }),

  workspaceFile: (path: string, workspace = "") =>
    req<WorkspaceFileResponse>(
      `/api/workspace/file?path=${encodeURIComponent(path)}${workspace ? `&workspace=${encodeURIComponent(workspace)}` : ""}`
    ),
  workspaceApply: (payload: { path: string; content: string; workspace?: string }) =>
    req<{ ok: boolean; path: string; rel_path: string; bytes_written: number }>("/api/workspace/apply", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  workspaceTree: (workspace = "", path = "", depth = 2) => {
    const p = new URLSearchParams();
    if (workspace) p.set("workspace", workspace);
    if (path) p.set("path", path);
    p.set("depth", String(depth));
    return req<{ ok: boolean; root: string; path: string; entries: WorkspaceTreeEntry[] }>(
      `/api/workspace/tree?${p.toString()}`
    );
  },
  workspaceCreate: (payload: { path: string; content?: string; is_dir?: boolean; workspace?: string }) =>
    req<{ ok: boolean; path: string; rel_path: string; is_dir: boolean }>("/api/workspace/create", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  terminalExec: (payload: { command: string; workspace?: string; timeout?: number }) =>
    req<{ ok: boolean; returncode?: number; stdout?: string; stderr?: string; cwd?: string; error?: string }>(
      "/api/terminal/exec",
      { method: "POST", body: JSON.stringify(payload) }
    ),

  // v6 Knowledge RAG
  knowledgeStatus: () =>
    req<{ ok: boolean; available: boolean; status: KnowledgeStatus; folders?: KnowledgeFolder[] }>(
      "/api/knowledge/status"
    ),
  knowledgeIndex: (payload: { workspace?: string; kind?: string } = {}) =>
    req<{ ok: boolean; workspace?: string; stats?: Record<string, unknown>; status?: KnowledgeStatus }>(
      "/api/knowledge/index",
      { method: "POST", body: JSON.stringify(payload) }
    ),
  knowledgeSearch: (payload: { query: string; scope?: string; workspace?: string; top_k?: number }) =>
    req<{ ok: boolean; query: string; results: KnowledgeSearchHit[] }>("/api/knowledge/search", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  knowledgeFolders: () => req<{ ok: boolean; folders: KnowledgeFolder[] }>("/api/knowledge/folders"),
  knowledgeAddFolder: (payload: { path: string; label?: string; kind?: string; index_now?: boolean }) =>
    req<{ ok: boolean; folder?: KnowledgeFolder; folders: KnowledgeFolder[] }>("/api/knowledge/folders", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  knowledgeRemoveFolder: (folderId: number | string) =>
    req<{ ok: boolean; folders: KnowledgeFolder[] }>(
      `/api/knowledge/folders/${encodeURIComponent(String(folderId))}`,
      { method: "DELETE" }
    ),

  // v6 Multi-Agent Teams
  listTeams: () =>
    req<{ ok: boolean; available: boolean; runs: TeamRunInfo[]; presets?: Record<string, unknown> }>("/api/teams"),
  runTeam: (payload: {
    goal: string;
    mode?: string;
    roles?: string[];
    workspace?: string;
    thread_id?: string;
    wait?: boolean;
  }) =>
    req<{ ok: boolean; run: TeamRunInfo }>("/api/teams/run", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getTeamDetail: (runId: string) =>
    req<{ ok: boolean; run: TeamRunInfo; board: TeamBoardMessage[] }>(
      `/api/teams/${encodeURIComponent(runId)}`
    ),
  cancelTeam: (runId: string) =>
    req<{ ok: boolean; run_id: string }>(`/api/teams/${encodeURIComponent(runId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({}),
    }),

  // v6 Visual Workflows
  listWorkflows: () =>
    req<{ ok: boolean; available: boolean; workflows: WorkflowDef[]; runs: WorkflowRunInfo[] }>("/api/workflows"),
  saveWorkflow: (workflow: Partial<WorkflowDef>) =>
    req<{ ok: boolean; workflow: WorkflowDef }>("/api/workflows", {
      method: "POST",
      body: JSON.stringify(workflow),
    }),
  deleteWorkflow: (wfId: string) =>
    req<{ ok: boolean; id: string }>(`/api/workflows/${encodeURIComponent(wfId)}`, { method: "DELETE" }),
  runWorkflow: (wfId: string, payload: { input?: string; workspace?: string; thread_id?: string } = {}) =>
    req<{ ok: boolean; run: WorkflowRunInfo }>(`/api/workflows/${encodeURIComponent(wfId)}/run`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listWorkflowRuns: () => req<{ ok: boolean; runs: WorkflowRunInfo[] }>("/api/workflows/runs"),

  // v6 Deep Research & Voice Presets
  runResearch: (payload: { query: string; depth?: "standard" | "deep"; max_sources?: number; thread_id?: string }) =>
    req<{ ok: boolean; result: Record<string, unknown> }>("/api/research/run", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  voicePresets: () =>
    req<{ ok: boolean; presets: VoicePresetInfo[]; presets_map?: Record<string, VoicePresetInfo> }>(
      "/api/voice/presets"
    ),

  // v7 APEX Command Center, Missions, Tool Forge, Experience Graph, Council & Checkpoints
  commandCenterOverview: () => req<CommandCenterOverview>("/api/command-center/overview"),

  listMissions: () =>
    req<{ ok: boolean; available?: boolean; missions: MissionInfo[]; findings: MissionFinding[] }>("/api/missions"),
  createMission: (payload: {
    name: string;
    goal: string;
    objective_criteria?: string;
    workspace_path?: string;
    cadence_s?: number;
  }) =>
    req<{ ok: boolean; mission: MissionInfo }>("/api/missions", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateMission: (id: number | string, patch: Partial<MissionInfo>) =>
    req<{ ok: boolean; mission: MissionInfo }>(`/api/missions/${encodeURIComponent(String(id))}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteMission: (id: number | string) =>
    req<{ ok: boolean }>(`/api/missions/${encodeURIComponent(String(id))}`, { method: "DELETE" }),
  runMissionNow: (id: number | string) =>
    req<{ ok: boolean; result?: Record<string, unknown> }>(
      `/api/missions/${encodeURIComponent(String(id))}/run`,
      { method: "POST", body: JSON.stringify({}) }
    ),
  ackMissionFinding: (id: number | string) =>
    req<{ ok: boolean }>(`/api/missions/findings/${encodeURIComponent(String(id))}/ack`, {
      method: "POST",
      body: JSON.stringify({}),
    }),

  listForgedTools: () =>
    req<{ ok: boolean; available?: boolean; tools: ForgedToolInfo[] }>("/api/forge/tools"),
  getForgedTool: (name: string) =>
    req<{ ok: boolean; tool: ForgedToolInfo }>(`/api/forge/tools/${encodeURIComponent(name)}`),
  forgeTool: (payload: {
    name: string;
    description: string;
    parameters?: Record<string, unknown>;
    code: string;
    test_code?: string;
    tier?: string;
  }) =>
    req<{ ok: boolean; tool?: ForgedToolInfo; result?: Record<string, unknown>; error?: string }>(
      "/api/forge/tools",
      { method: "POST", body: JSON.stringify(payload) }
    ),
  testForgedTool: (name: string) =>
    req<{ ok: boolean; result?: Record<string, unknown> }>(
      `/api/forge/tools/${encodeURIComponent(name)}/test`,
      { method: "POST", body: JSON.stringify({}) }
    ),
  toggleForgedTool: (name: string, enabled: boolean) =>
    req<{ ok: boolean; enabled: boolean }>(`/api/forge/tools/${encodeURIComponent(name)}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    }),
  deleteForgedTool: (name: string) =>
    req<{ ok: boolean }>(`/api/forge/tools/${encodeURIComponent(name)}`, { method: "DELETE" }),

  experienceGraph: () => req<{ ok: boolean } & GraphSnapshot>("/api/experience/graph"),
  experiencePlaybooks: () => req<{ ok: boolean; playbooks: ExperiencePlaybook[] }>("/api/experience/playbooks"),
  experienceFixes: () => req<{ ok: boolean; fixes: ExperienceFix[] }>("/api/experience/fixes"),
  experienceSearch: (query: string, workspace = "") =>
    req<{ ok: boolean; fixes: ExperienceFix[]; playbooks: ExperiencePlaybook[]; graph: GraphSnapshot }>(
      "/api/experience/search",
      { method: "POST", body: JSON.stringify({ query, ...(workspace ? { workspace } : {}) }) }
    ),

  councilDeliberate: (payload: { question: string; mode?: "consensus" | "adversarial" | "code_audit"; workspace?: string; thread_id?: string }) =>
    req<{ ok: boolean; result: CouncilResult; artifact?: Record<string, unknown> | null }>(
      "/api/council/deliberate",
      { method: "POST", body: JSON.stringify(payload) }
    ),

  listCheckpoints: (workspace = "") =>
    req<{ ok: boolean; available?: boolean; checkpoints: CheckpointInfo[] }>(
      `/api/checkpoints${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ""}`
    ),
  createCheckpoint: (payload: { workspace?: string; label?: string; source?: string }) =>
    req<{ ok: boolean; checkpoint: CheckpointInfo }>("/api/checkpoints", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  diffCheckpoint: (id: string) =>
    req<{ ok: boolean; added?: string[]; modified?: string[]; deleted?: string[]; unified_diff?: string }>(
      `/api/checkpoints/${encodeURIComponent(id)}/diff`
    ),
  restoreCheckpoint: (id: string, create_safety_backup = true) =>
    req<{ ok: boolean; result?: Record<string, unknown> }>(
      `/api/checkpoints/${encodeURIComponent(id)}/restore`,
      { method: "POST", body: JSON.stringify({ create_safety_backup }) }
    ),
  deleteCheckpoint: (id: string) =>
    req<{ ok: boolean }>(`/api/checkpoints/${encodeURIComponent(id)}`, { method: "DELETE" }),

  // v8 SINGULARITY: Photographic Recall, App Studio, Goal Planner, Telemetry & Remote Bridge
  recallTimeline: (kind = "", sinceHours = 24, limit = 60) => {
    const p = new URLSearchParams({ since_hours: String(sinceHours), limit: String(limit) });
    if (kind) p.set("kind", kind);
    return req<{ ok: boolean; snapshots: RecallSnapshot[] }>(`/api/recall/timeline?${p.toString()}`);
  },
  recallSearch: (q: string, kind = "", sinceHours = 168) => {
    const p = new URLSearchParams({ q, since_hours: String(sinceHours) });
    if (kind) p.set("kind", kind);
    return req<{ ok: boolean; results: RecallSnapshot[] }>(`/api/recall/search?${p.toString()}`);
  },
  recallClipboard: (limit = 30) =>
    req<{ ok: boolean; items: RecallSnapshot[] }>(`/api/recall/clipboard?limit=${limit}`),
  recallSummary: (hours = 24) =>
    req<{ ok: boolean; summary: RecallSummary }>(`/api/recall/summary?hours=${hours}`),
  recallSnapshot: (payload: { kind: string; content: string; app_name?: string; window_title?: string; url?: string }) =>
    req<{ ok: boolean; snapshot: RecallSnapshot }>("/api/recall/snapshot", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listApps: () => req<{ ok: boolean; apps: MiniAppInfo[] }>("/api/apps"),
  getApp: (slug: string) => req<{ ok: boolean; app: MiniAppInfo }>(`/api/apps/${encodeURIComponent(slug)}`),
  publishApp: (payload: { slug: string; title: string; html_code: string; description?: string; category?: string }) =>
    req<{ ok: boolean; app: MiniAppInfo }>("/api/apps", { method: "POST", body: JSON.stringify(payload) }),
  deleteApp: (slug: string) => req<{ ok: boolean }>(`/api/apps/${encodeURIComponent(slug)}`, { method: "DELETE" }),

  listPlans: () => req<{ ok: boolean; plans: GoalPlan[] }>("/api/plans"),
  createPlan: (payload: { goal: string; title?: string; workspace_path?: string }) =>
    req<{ ok: boolean; plan: GoalPlan }>("/api/plans", { method: "POST", body: JSON.stringify(payload) }),
  executePlan: (planId: string, maxParallel = 3) =>
    req<{ ok: boolean; plan: GoalPlan }>(`/api/plans/${encodeURIComponent(planId)}/execute`, {
      method: "POST",
      body: JSON.stringify({ max_parallel: maxParallel }),
    }),
  planTaskAction: (planId: string, taskId: string, action: "skip" | "retry" | "complete") =>
    req<{ ok: boolean; plan: GoalPlan }>(
      `/api/plans/${encodeURIComponent(planId)}/tasks/${encodeURIComponent(taskId)}/action`,
      { method: "POST", body: JSON.stringify({ action }) }
    ),
  deletePlan: (planId: string) => req<{ ok: boolean }>(`/api/plans/${encodeURIComponent(planId)}`, { method: "DELETE" }),

  telemetryAnalytics: (hours = 168) =>
    req<{ ok: boolean; analytics: TelemetryAnalytics }>(`/api/telemetry/analytics?hours=${hours}`),
  telemetryRecommend: (text: string) =>
    req<{ ok: boolean; recommendation: Record<string, unknown> }>("/api/telemetry/recommend", {
      method: "POST",
      body: JSON.stringify({ text }),
    }),

  remoteInfo: () => req<{ ok: boolean; available?: boolean; info: RemoteBridgeInfo }>("/api/remote/info"),
  remoteConfig: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; info: RemoteBridgeInfo }>("/api/remote/config", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  remoteNotify: (payload: { title?: string; message?: string; level?: string }) =>
    req<{ ok: boolean; result?: Record<string, unknown> }>("/api/remote/notify", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // v9 CELESTIA: Tree-of-Thought, Arena, Neural Foresight & Prompt Evolver
  celestiaReason: (
    payload: {
      problem: string;
      branches?: number;
      depth?: number;
      verify_code?: boolean;
      workspace?: string;
      thread_id?: string;
      persist_chat?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      result?: CelestiaTreeRun;
      artifact?: Record<string, unknown> | null;
    }>("/api/celestia/reason", { method: "POST", body: JSON.stringify(payload), ...opts }),
  celestiaHistory: (limit = 20, opts?: ReqOpts) =>
    req<{ ok: boolean; runs: CelestiaTreeRun[] }>(`/api/celestia/history?limit=${limit}`, opts),

  celestiaArenaRun: (
    payload: {
      target: string;
      kind?: "code" | "architecture" | "claim";
      test_code?: string;
      thread_id?: string;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      result?: ArenaRunResult;
      artifact?: Record<string, unknown> | null;
    }>("/api/celestia/arena/run", { method: "POST", body: JSON.stringify(payload), ...opts }),
  celestiaArenaHistory: (limit = 20, opts?: ReqOpts) =>
    req<{ ok: boolean; runs: ArenaRunResult[] }>(`/api/celestia/arena/history?limit=${limit}`, opts),

  celestiaForesight: (workspace = "", limit = 6, opts?: ReqOpts) => {
    const p = new URLSearchParams({ limit: String(limit) });
    if (workspace) p.set("workspace", workspace);
    return req<{ ok: boolean; predictions: ForesightPrediction[]; weights: ForesightWeight[] }>(
      `/api/celestia/foresight?${p.toString()}`,
      opts
    );
  },
  celestiaForesightFeedback: (payload: { prediction_id: string; action_kind: string; accepted: boolean }, opts?: ReqOpts) =>
    req<{ ok: boolean; weights: ForesightWeight[] }>("/api/celestia/foresight/feedback", {
      method: "POST",
      body: JSON.stringify(payload),
      ...opts,
    }),

  celestiaEvolverStatus: (opts?: ReqOpts) => req<{ ok: boolean } & EvolverStatus>("/api/celestia/evolver/status", opts),
  celestiaEvolverEvolve: (
    domainOrPayload: string | { domain: string; run_id?: string; async_mode?: boolean },
    opts?: ReqOpts
  ) => {
    const body = typeof domainOrPayload === "string" ? { domain: domainOrPayload } : domainOrPayload;
    return req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      evolution?: Record<string, unknown>;
      status?: EvolverStatus;
    }>("/api/celestia/evolver/evolve", { method: "POST", body: JSON.stringify(body), ...opts });
  },
  celestiaEvolverRollback: (domain: string, target_genome_id?: number, opts?: ReqOpts) =>
    req<{ ok: boolean; rollback?: Record<string, unknown>; status?: EvolverStatus }>(
      "/api/celestia/evolver/rollback",
      { method: "POST", body: JSON.stringify({ domain, ...(target_genome_id ? { target_genome_id } : {}) }), ...opts }
    ),

  // v10 OUROBOROS: Self-Sustaining Metabolism, Immune System, Compute Governor & Capability Sentinel
  ouroborosOverview: (opts?: ReqOpts) => req<OuroborosOverview>("/api/ouroboros/overview", opts),
  ouroborosRunCycle: (
    payload: { trigger?: string; workspace_path?: string; run_id?: string; async_mode?: boolean } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      cycle?: Record<string, unknown>;
      status?: Record<string, unknown>;
    }>("/api/ouroboros/cycle", { method: "POST", body: JSON.stringify(payload), ...opts }),
  ouroborosConfig: (payload: { enabled?: boolean; cadence_s?: number }, opts?: ReqOpts) =>
    req<{ ok: boolean; status?: Record<string, unknown> }>("/api/ouroboros/config", {
      method: "PATCH",
      body: JSON.stringify(payload),
      ...opts,
    }),
  rsiConveyorStatus: (opts?: ReqOpts) =>
    req<{ ok: boolean; conveyor?: import("./types").ArchitectConveyorStatus }>("/api/rsi/conveyor", opts),
  rsiConveyorConfig: (
    payload: {
      enabled?: boolean;
      auto_refill?: boolean;
      auto_drain?: boolean;
      architect_shade_id?: string;
      scope_mode?: string;
      low_watermark?: number;
      high_watermark?: number;
      max_parallel_per_wave?: number;
      reset_circuit_breaker?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; conveyor?: import("./types").ArchitectConveyorStatus }>("/api/rsi/conveyor/config", {
      method: "PATCH",
      body: JSON.stringify(payload),
      ...opts,
    }),
  rsiConveyorRefill: (payload: { async_mode?: boolean } = { async_mode: true }, opts?: ReqOpts) =>
    req<{ ok: boolean; accepted?: boolean; result?: Record<string, unknown>; conveyor?: import("./types").ArchitectConveyorStatus }>(
      "/api/rsi/conveyor/refill",
      { method: "POST", body: JSON.stringify(payload), ...opts }
    ),
  rsiConveyorDrain: (opts?: ReqOpts) =>
    req<{ ok: boolean; result?: Record<string, unknown>; conveyor?: import("./types").ArchitectConveyorStatus }>(
      "/api/rsi/conveyor/drain",
      { method: "POST", body: JSON.stringify({}), ...opts }
    ),
  rsiConveyorManageItem: (
    itemId: number,
    payload: { action: "prioritize" | "dismiss" | "retry"; priority?: number },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; result?: Record<string, unknown>; conveyor?: import("./types").ArchitectConveyorStatus }>(
      `/api/rsi/conveyor/items/${itemId}`,
      { method: "POST", body: JSON.stringify(payload), ...opts }
    ),
  athenaStatus: (opts?: ReqOpts) =>
    req<{ ok: boolean; athena?: import("./types").AthenaStatusSnapshot }>("/api/athena/status", opts),
  athenaConfig: (
    payload: {
      enabled?: boolean;
      auto_summit?: boolean;
      auto_drain?: boolean;
      low_watermark?: number;
      high_watermark?: number;
      max_parallel_per_wave?: number;
      max_frontend_per_wave?: number;
      min_review_score?: number;
      reset_circuit_breaker?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; athena?: import("./types").AthenaStatusSnapshot }>("/api/athena/config", {
      method: "PATCH",
      body: JSON.stringify(payload),
      ...opts,
    }),
  athenaSummits: (limit = 10, opts?: ReqOpts) =>
    req<{ ok: boolean; summits?: import("./types").AthenaSummitRecord[] }>(`/api/athena/summits?limit=${limit}`, opts),
  athenaConveneSummit: (payload: { user_pitch?: string; async_mode?: boolean } = {}, opts?: ReqOpts) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      result?: { summit?: import("./types").AthenaSummitRecord; stocked?: number; skipped?: boolean; reason?: string; error?: string };
      athena?: import("./types").AthenaStatusSnapshot;
    }>("/api/athena/summits/convene", { method: "POST", body: JSON.stringify(payload), ...opts }),
  athenaAddDirective: (text: string, opts?: ReqOpts) =>
    req<{ ok: boolean; directive?: import("./types").AthenaDirective; athena?: import("./types").AthenaStatusSnapshot }>(
      "/api/athena/directives",
      { method: "POST", body: JSON.stringify({ text }), ...opts }
    ),
  athenaDeleteDirective: (directiveId: string, opts?: ReqOpts) =>
    req<{ ok: boolean; athena?: import("./types").AthenaStatusSnapshot }>(
      `/api/athena/directives/${encodeURIComponent(directiveId)}`,
      { method: "DELETE", ...opts }
    ),
  athenaCodebaseMap: (refresh = false, opts?: ReqOpts) =>
    req<{ ok: boolean; codebase_health?: import("./types").AthenaCodebaseHealth }>(
      `/api/athena/codebase-map${refresh ? "?refresh=1" : ""}`,
      opts
    ),
  athenaDrain: (opts?: ReqOpts) =>
    req<{ ok: boolean; result?: Record<string, unknown>; athena?: import("./types").AthenaStatusSnapshot }>(
      "/api/athena/drain",
      { method: "POST", body: JSON.stringify({}), ...opts }
    ),
  athenaManageItem: (
    itemId: number,
    payload: { action: "prioritize" | "dismiss" | "retry"; priority?: number },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; result?: Record<string, unknown>; athena?: import("./types").AthenaStatusSnapshot }>(
      `/api/athena/items/${itemId}`,
      { method: "POST", body: JSON.stringify(payload), ...opts }
    ),
  immuneStatus: (opts?: ReqOpts) => req<{ ok: boolean; status?: Record<string, unknown> }>("/api/immune/status", opts),
  immuneHealNow: (payload: { run_id?: string; async_mode?: boolean } = {}, opts?: ReqOpts) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      result?: Record<string, unknown>;
      status?: Record<string, unknown>;
    }>("/api/immune/heal", { method: "POST", body: JSON.stringify(payload), ...opts }),
  governorStatus: (opts?: ReqOpts) => req<{ ok: boolean; status?: Record<string, unknown> }>("/api/governor/status", opts),
  governorConfig: (payload: { mode?: string; daily_budget_usd?: number }, opts?: ReqOpts) =>
    req<{ ok: boolean; status?: Record<string, unknown> }>("/api/governor/config", {
      method: "PATCH",
      body: JSON.stringify(payload),
      ...opts,
    }),
  sentinelRun: (payload: { run_id?: string; async_mode?: boolean } = {}, opts?: ReqOpts) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      run?: Record<string, unknown>;
      history?: Record<string, unknown>;
    }>("/api/sentinel/run", { method: "POST", body: JSON.stringify(payload), ...opts }),
  sentinelHistory: (limit = 25) =>
    req<{ ok: boolean; latest?: Record<string, unknown> | null; trend?: Array<Record<string, unknown>>; runs?: Array<Record<string, unknown>> }>(
      `/api/sentinel/history?limit=${limit}`
    ),

  sendApproval: (approval_id: string, decision: "approve" | "deny", thread_id?: string) =>
    req<{ ok: boolean; decision?: string }>("/api/chat/approval", {
      method: "POST",
      body: JSON.stringify({ approval_id, decision, ...(thread_id ? { thread_id } : {}) }),
    }),
  setTrustMode: (trust_mode: TrustMode, thread_id?: string) =>
    req<{ ok: boolean; trust_mode: TrustMode }>("/api/trust", {
      method: "POST",
      body: JSON.stringify({ trust_mode, ...(thread_id ? { thread_id } : {}) }),
    }),
  setDndMode: (enabled: boolean) =>
    req<{ ok: boolean; enabled: boolean }>("/api/dnd", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  setOverlayCompact: (compact: boolean) =>
    req<{ ok: boolean; compact: boolean }>("/api/overlay/compact", {
      method: "POST",
      body: JSON.stringify({ compact }),
    }),
  voicePtt: (active?: boolean) =>
    req<{ ok: boolean }>("/api/voice/ptt", {
      method: "POST",
      body: JSON.stringify(active === undefined ? {} : { active }),
    }),
  voiceLive: (enabled: boolean) =>
    req<{ ok: boolean; enabled: boolean }>("/api/voice/live", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  voiceBargeIn: () =>
    req<{ ok: boolean }>("/api/voice/barge_in", {
      method: "POST",
      body: JSON.stringify({}),
    }),

  getMemory: (q = "") =>
    req<{
      ok: boolean;
      memories: MemoryRecordItem[];
      diary: Array<Record<string, unknown>>;
      open_loops: OpenLoopItem[];
      activity: Array<Record<string, unknown>>;
    }>(`/api/memory${q ? `?q=${encodeURIComponent(q)}` : ""}`),
  createMemory: (payload: { category: string; content: string; importance?: number; pinned?: boolean }) =>
    req<{ ok: boolean; memory: MemoryRecordItem }>("/api/memory", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateMemory: (id: number, patch: { category?: string; content?: string; importance?: number; pinned?: boolean }) =>
    req<{ ok: boolean; memory: MemoryRecordItem }>(`/api/memory/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteMemory: (id: number) => req<{ ok: boolean }>(`/api/memory/${id}`, { method: "DELETE" }),
  restoreMemory: (id: number) =>
    req<{ ok: boolean; id: number }>(`/api/memory/${id}/restore`, {
      method: "POST",
      body: JSON.stringify({}),
    }),
  resolveOpenLoop: (id: number, status: "resolved" | "dismissed" = "resolved") =>
    req<{ ok: boolean; id: number; status: string }>(`/api/open-loops/${id}/resolve`, {
      method: "POST",
      body: JSON.stringify({ status }),
    }),

  getRuns: () => req<RunsResponse>("/api/runs"),
  getRsiOverview: () => req<Record<string, unknown>>("/api/rsi/overview"),
  cancelRun: async (id: string): Promise<CancelRunResponse> => {
    const res = await fetch(`/api/runs/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (res.status === 409) {
      const data = (await res.json().catch(() => ({}))) as Record<string, unknown>;
      return {
        ok: false,
        conflict: true,
        run_id: id,
        status: String(data.status || "finished"),
        error: String(data.error || "Run already finished"),
      };
    }
    if (!res.ok) {
      const txt = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}: ${txt || res.statusText}`);
    }
    return (await res.json()) as CancelRunResponse;
  },
  getShellLogs: (taskId: string) =>
    req<ShellLogsResponse>(`/api/runs/shell/${encodeURIComponent(taskId)}/logs`),
  getProjectRunLogs: (runId: number | string) =>
    req<ProjectRunLogsResponse>(`/api/projects/runs/${encodeURIComponent(String(runId))}/logs`),
  getProjectRunDiff: (runId: number | string) =>
    req<RunDiffResponse>(`/api/projects/runs/${encodeURIComponent(String(runId))}/diff`),
  getRsiRunDiff: (runId: number | string) =>
    req<RunDiffResponse>(`/api/rsi/runs/${encodeURIComponent(String(runId))}/diff`),
  mergeRsiRun: (runId: number | string) =>
    req<{ ok: boolean; run_id: number; error?: string }>(`/api/rsi/runs/${encodeURIComponent(String(runId))}/merge`, {
      method: "POST",
      body: JSON.stringify({}),
    }),
  rejectRsiRun: (runId: number | string, reason?: string) =>
    req<{ ok: boolean; run_id: number; error?: string }>(`/api/rsi/runs/${encodeURIComponent(String(runId))}/reject`, {
      method: "POST",
      body: JSON.stringify(reason ? { reason } : {}),
    }),

  listAutomations: () => req<{ ok: boolean; automations: AutomationItem[] }>("/api/automations"),
  createAutomation: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; automation: AutomationItem }>("/api/automations", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateAutomation: (id: number, patch: Record<string, unknown>) =>
    req<{ ok: boolean; automation: AutomationItem }>(`/api/automations/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteAutomation: (id: number) =>
    req<{ ok: boolean }>(`/api/automations/${id}`, { method: "DELETE" }),
  runAutomation: (id: number) =>
    req<{ ok: boolean }>(`/api/automations/${id}/run`, { method: "POST", body: JSON.stringify({}) }),

  listSkills: () => req<{ ok: boolean; skills: SkillItem[] }>("/api/skills"),
  createSkill: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; skill: SkillItem }>("/api/skills", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateSkill: (slug: string, patch: Record<string, unknown>) =>
    req<{ ok: boolean; skill: SkillItem }>(`/api/skills/${encodeURIComponent(slug)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteSkill: (slug: string) =>
    req<{ ok: boolean }>(`/api/skills/${encodeURIComponent(slug)}`, { method: "DELETE" }),

  getMcp: () => req<{ ok: boolean; servers: unknown[]; presets: unknown[] }>("/api/mcp"),
  installMcpPreset: (preset_id: string, env?: Record<string, string>, args?: string[]) =>
    req<{ ok: boolean }>("/api/mcp/install", {
      method: "POST",
      body: JSON.stringify({ preset_id, ...(env ? { env } : {}), ...(args ? { args } : {}) }),
    }),
  addMcpServer: (payload: { name: string; command: string; args?: string[]; env?: Record<string, string> }) =>
    req<{ ok: boolean }>("/api/mcp/servers", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteMcp: (name: string) =>
    req<{ ok: boolean }>(`/api/mcp/${encodeURIComponent(name)}`, { method: "DELETE" }),

  getSettings: () => req<Record<string, unknown>>("/api/settings"),
  updateSettings: (payload: Record<string, unknown>) =>
    req<{ ok: boolean }>("/api/settings", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  contextWindows: () => req<{ ok: boolean; windows: Array<{ process: string; title: string }> }>("/api/context/windows"),
  contextTabs: () => req<{ ok: boolean; tabs: Array<{ id?: string; title?: string; url?: string }> }>("/api/context/tabs"),
  contextFiles: (dir = "", q = "") =>
    req<{ ok: boolean; dir: string; files: Array<{ name: string; rel_path?: string; path: string; is_dir: boolean }> }>(
      `/api/context/files?dir=${encodeURIComponent(dir)}&q=${encodeURIComponent(q)}`
    ),

  gitStatus: (workspace = "") =>
    req<GitStatusResponse>(`/api/git/status${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ""}`),
  gitDiff: (workspace = "", file = "") => {
    const params = new URLSearchParams();
    if (workspace) params.set("workspace", workspace);
    if (file) params.set("file", file);
    const qs = params.toString();
    return req<GitDiffResponse>(`/api/git/diff${qs ? `?${qs}` : ""}`);
  },
  gitPush: async (payload: { message?: string; workspace?: string; files?: string[] } = {}): Promise<GitPushResponse> => {
    const res = await fetch("/api/git/push", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = (await res.json().catch(() => ({}))) as GitPushResponse;
    if (!res.ok) {
      return {
        ...data,
        ok: false,
        error: data.error || `HTTP ${res.status}: ${res.statusText}`,
      };
    }
    return data;
  },

  // v11 THE HEAVENLY PRINCIPLES, Five Living Shades, Conclave Chronicle & Token Optimizer
  shadesStatus: (opts?: ReqOpts) => req<ShadesStatusResponse>("/api/shades/status", opts),
  invokeShade: (
    shadeId: string,
    body: {
      task: string;
      workspace_path?: string;
      thread_id?: string;
      allow_exiled_dialogue?: boolean;
      record_chamber?: boolean;
      sovereign_authorized?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      entity_id?: string;
      shade_id?: string;
      name?: string;
      mood_state?: string;
      status?: string;
      stance?: string;
      tier?: string;
      model?: string;
      reply?: string;
      blocked_exile?: boolean;
      tool_calls?: number;
      shade_meta?: ShadeMessageMeta;
      status_snapshot?: Record<string, unknown>;
    }>(`/api/shades/${encodeURIComponent(shadeId)}/invoke`, {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),

  getEntityConversation: (entityId: string, opts?: ReqOpts) =>
    req<{
      ok: boolean;
      entity_id: string;
      messages: Array<{
        id: string;
        role: "user" | "assistant";
        entity_id?: string;
        content: string;
        stance?: string;
        mood_state?: string;
        model?: string;
        ts: string;
      }>;
    }>(`/api/shades/${encodeURIComponent(entityId)}/conversation`, opts),

  clearEntityConversation: (entityId: string, opts?: ReqOpts) =>
    req<{ ok: boolean; entity_id: string; messages: [] }>(
      `/api/shades/${encodeURIComponent(entityId)}/conversation`,
      { method: "DELETE", ...opts }
    ),
  issueDecree: (
    body: { goal: string; shade_ids?: string[]; workspace_path?: string; thread_id?: string; run_id?: string; async_mode?: boolean },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      decree_id?: string;
      pipeline?: string[];
      mode?: string;
      goal?: string;
      participating_shades?: string[];
      exiled_takeovers?: string[];
      stages?: Array<Record<string, unknown>>;
      verdict?: string;
      reply?: string;
      shade_meta?: ShadeMessageMeta;
    }>("/api/shades/decree", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  shadeTribunal: (
    body: {
      action: string;
      shade_id?: string;
      authority?: string;
      transfer_to?: string;
      reason?: string;
      custom_challenge?: string;
      reclaim_transferred?: boolean;
      enabled?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      action?: string;
      edict?: Record<string, unknown>;
      trial_result?: Record<string, unknown>;
      status?: ShadesStatusResponse;
    }>("/api/shades/tribunal", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  listShadeMeetings: (params?: {
    mode?: string;
    shade_id?: string;
    supervised?: boolean;
    has_rejections?: boolean;
    has_interventions?: boolean;
    search?: string;
    limit?: number;
    offset?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params?.mode) qs.set("mode", params.mode);
    if (params?.shade_id) qs.set("shade_id", params.shade_id);
    if (params?.supervised !== undefined) qs.set("supervised", params.supervised ? "1" : "0");
    if (params?.has_rejections) qs.set("has_rejections", "1");
    if (params?.has_interventions) qs.set("has_interventions", "1");
    if (params?.search) qs.set("search", params.search);
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.offset) qs.set("offset", String(params.offset));
    const q = qs.toString();
    return req<{ ok: boolean; meetings: MeetingRecord[]; total: number; stats: Record<string, number> }>(
      `/api/shades/meetings${q ? `?${q}` : ""}`
    );
  },
  getShadeMeeting: (meetingId: string) =>
    req<{ ok: boolean; meeting: MeetingRecord }>(`/api/shades/meetings/${encodeURIComponent(meetingId)}`),
  exportShadeMeeting: (meetingId: string) =>
    req<{ ok: boolean; meeting_id: string; filename: string; markdown: string }>(
      `/api/shades/meetings/${encodeURIComponent(meetingId)}/export`
    ),
  shadeChronicle: (params?: { limit?: number; kind?: string; shade_id?: string }) => {
    const qs = new URLSearchParams();
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.kind) qs.set("kind", params.kind);
    if (params?.shade_id) qs.set("shade_id", params.shade_id);
    const q = qs.toString();
    return req<{ ok: boolean; events: ChronicleEvent[] }>(`/api/shades/chronicle${q ? `?${q}` : ""}`);
  },
  callShadeMeeting: (
    body: {
      caller_id: string;
      invitee_ids: string[];
      topic: string;
      supervised?: boolean;
      max_rounds?: number;
      auto_approve?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      meeting_id?: string;
      meeting?: MeetingRecord;
    }>("/api/shades/meetings/call", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  conveneSovereignAudience: (
    body: {
      target_shade_ids: string[];
      purpose?: string;
      agenda: string;
      reward_or_discipline?: Record<string, unknown>;
      auto_approve?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      meeting_id?: string;
      meeting?: MeetingRecord;
    }>("/api/shades/meetings/audience", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  interveneShadeMeeting: (
    meetingId: string,
    body: {
      action: string;
      actor?: string;
      target_shade_id?: string;
      authority?: string;
      transfer_to?: string;
      statement?: string;
      reason?: string;
      enforce_now?: boolean;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      meeting_id?: string;
      live_queued?: boolean;
      meeting?: MeetingRecord;
      intervention?: Record<string, unknown>;
      reaction_turn?: Record<string, unknown>;
      reaction_turns?: Array<Record<string, unknown>>;
      fruit_summary?: string;
      accord_result?: Record<string, unknown>;
      blocked_plan_mode?: boolean;
      decision?: string;
      rationale?: string;
      error?: string;
    }>(`/api/shades/meetings/${encodeURIComponent(meetingId)}/intervene`, {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  shadesParliamentStatus: (opts?: ReqOpts) =>
    req<import("./types").ParliamentStatusResponse>("/api/shades/parliament", opts),
  shadesParliamentCalculus: (shadeId?: string, opts?: ReqOpts) => {
    const clean = shadeId?.trim();
    const qs = clean ? `?shade_id=${encodeURIComponent(clean)}` : "";
    return req<{
      ok: boolean;
      calculus:
        | Record<string, import("./types").ShadePoliticalCalculus>
        | import("./types").ShadePoliticalCalculus;
      shade_id?: string;
    }>(`/api/shades/parliament/calculus${qs}`, opts);
  },
  proposeParliamentBill: (
    body: {
      sponsor_id: string;
      title: string;
      clause: string;
      rationale?: string;
      effect_kind?: string;
      effect_params?: Record<string, unknown>;
      auto_vote?: boolean;
      auto_throne_review?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      bill: import("./types").ParliamentBill;
      law?: import("./types").ParliamentLaw | null;
      decision?: string;
    }>("/api/shades/parliament/bills", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  voteParliamentBill: (
    billId: string,
    body: { voter_shade_id: string; vote: "aye" | "nay"; reason?: string; auto_throne_review?: boolean },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; bill: import("./types").ParliamentBill }>(
      `/api/shades/parliament/bills/${encodeURIComponent(billId)}/vote`,
      {
        method: "POST",
        body: JSON.stringify(body),
        ...opts,
      }
    ),
  stampParliamentBill: (
    billId: string,
    body: { decision?: "approve" | "veto"; rationale?: string; actor?: string } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      decision: string;
      bill: import("./types").ParliamentBill;
      law?: import("./types").ParliamentLaw | null;
      crown?: import("./types").CrownStatus;
    }>(`/api/shades/parliament/bills/${encodeURIComponent(billId)}/stamp`, {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  proposeCrownCharter: (
    body: {
      sponsor_id: string;
      title: string;
      clause: string;
      effect_kind?: string;
      effect_params?: Record<string, unknown>;
      rationale?: string;
      auto_override_if_vetoed?: boolean;
      allow_throne_counterplay?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      bill: import("./types").ParliamentBill;
      law?: import("./types").ParliamentLaw | null;
      overridden?: boolean;
      crown?: import("./types").CrownStatus;
    }>("/api/shades/parliament/charters", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  overrideThroneVeto: (
    billId: string,
    body: { caller_id?: string; allow_throne_counterplay?: boolean; counterplay_strategy?: string } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      overridden: boolean;
      bill: import("./types").ParliamentBill;
      law?: import("./types").ParliamentLaw | null;
      counterplay?: import("./types").ThroneCounterplayRecord | null;
      crown?: import("./types").CrownStatus;
    }>(`/api/shades/parliament/bills/${encodeURIComponent(billId)}/override`, {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  throneCounterManeuver: (
    body: { strategy?: string; target_shade_id?: string } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      counterplay: import("./types").ThroneCounterplayRecord;
      crown?: import("./types").CrownStatus;
    }>("/api/shades/parliament/counterplay", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  fileThroneComplaint: (
    body: {
      complainant_id: string;
      accused_shade_id: string;
      grievance: string;
      evidence?: string;
      requested_remedy?: string;
      auto_adjudicate?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      complaint: import("./types").ThroneComplaint;
      ruling?: import("./types").ThroneComplaintRuling | null;
      intervened?: boolean;
    }>("/api/shades/parliament/complaints", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  adjudicateThroneComplaint: (
    complaintId: string,
    body: { decision?: string; action?: string; rationale?: string; actor?: string } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      intervened: boolean;
      decision: string;
      complaint: import("./types").ThroneComplaint;
      ruling: import("./types").ThroneComplaintRuling;
    }>(`/api/shades/parliament/complaints/${encodeURIComponent(complaintId)}/ruling`, {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  celestiaParliamentBills: <T = unknown>(
    params?: { stage?: string; active_only?: boolean; limit?: number },
    opts?: ReqOpts
  ) => {
    const q = new URLSearchParams();
    if (params?.stage) q.set("stage", params.stage);
    if (params?.active_only) q.set("active_only", "true");
    if (typeof params?.limit === "number") q.set("limit", String(params.limit));
    const qs = q.toString();
    return req<T>(`/api/celestia/parliament/bills${qs ? `?${qs}` : ""}`, opts);
  },
  proposeParliamentAmendment: <T = unknown>(
    body: {
      bill_id: string;
      faction: string;
      clause: string;
      title?: string;
      proposer_id?: string;
      stance?: string;
    },
    opts?: ReqOpts
  ) =>
    req<T>("/api/celestia/parliament/amendments", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  celestiaAutonomyStatus: (opts?: ReqOpts) =>
    req<{ ok: boolean; status: import("./types").CelestiaAutonomyStatus }>("/api/celestia/autonomy/status", opts),
  celestiaAutonomyConfig: (
    patch: {
      enabled?: boolean;
      oversight_cadence_s?: number;
      shade_pulse_cadence_s?: number;
      conclave_cadence_s?: number;
      auto_approve_accords?: boolean;
      auto_remediate?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{ ok: boolean; status: import("./types").CelestiaAutonomyStatus }>("/api/celestia/autonomy/config", {
      method: "PATCH",
      body: JSON.stringify(patch),
      ...opts,
    }),
  celestiaRunOversight: (
    body: { trigger?: string; workspace_path?: string; run_id?: string; async_mode?: boolean } = {},
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      report?: import("./types").OversightReport;
      status?: import("./types").CelestiaAutonomyStatus;
    }>("/api/celestia/autonomy/oversight", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  celestiaTriggerPulse: (
    body: {
      kind: "shade" | "conclave";
      shade_id?: string;
      caller_id?: string;
      invitee_ids?: string[];
      summary?: string;
      run_id?: string;
      async_mode?: boolean;
    },
    opts?: ReqOpts
  ) =>
    req<{
      ok: boolean;
      accepted?: boolean;
      run_id?: string;
      result?: Record<string, unknown>;
      status?: import("./types").CelestiaAutonomyStatus;
    }>("/api/celestia/autonomy/pulse", {
      method: "POST",
      body: JSON.stringify(body),
      ...opts,
    }),
  celestiaJobs: (limit = 40, opts?: ReqOpts) =>
    req<{ ok: boolean; jobs: CelestiaJobSnapshot[] }>(`/api/celestia/jobs?limit=${limit}`, opts),
  cancelCelestiaJob: (runId: string, opts?: ReqOpts) =>
    req<{ ok: boolean; run_id: string; cancelled: boolean; status?: string; error?: string }>(
      `/api/celestia/jobs/${encodeURIComponent(runId)}/cancel`,
      { method: "POST", body: JSON.stringify({}), ...opts }
    ),
  celestiaBlackboardList: (params?: { status?: string; target_shade_id?: string; kind?: string; limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.status) qs.set("status", params.status);
    if (params?.target_shade_id) qs.set("target_shade_id", params.target_shade_id);
    if (params?.kind) qs.set("kind", params.kind);
    if (params?.limit) qs.set("limit", String(params.limit));
    const q = qs.toString();
    return req<{ ok: boolean; items: import("./types").BlackboardItem[] }>(
      `/api/celestia/blackboard${q ? `?${q}` : ""}`
    );
  },
  celestiaBlackboardAction: (body: {
    action: "post" | "claim" | "resolve";
    item_id?: string;
    author_id?: string;
    title?: string;
    body?: string;
    kind?: string;
    target_shade_id?: string;
    priority?: string;
    resolution?: string;
  }) =>
    req<{ ok: boolean; item: import("./types").BlackboardItem }>("/api/celestia/blackboard", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  celestiaAuditList: (params?: { shade_id?: string; unaudited_only?: boolean; flagged_only?: boolean; limit?: number; reports_limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.shade_id) qs.set("shade_id", params.shade_id);
    if (params?.unaudited_only) qs.set("unaudited_only", "1");
    if (params?.flagged_only) qs.set("flagged_only", "1");
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.reports_limit) qs.set("reports_limit", String(params.reports_limit));
    const q = qs.toString();
    return req<{
      ok: boolean;
      entries: import("./types").AuditLedgerEntry[];
      reports: import("./types").OversightReport[];
    }>(`/api/celestia/audit${q ? `?${q}` : ""}`);
  },
  tokenSavingsStatus: () => req<{ ok: boolean; stats: TokenSavingsStats }>("/api/telemetry/token-savings"),
  updateTokenSavings: (patch: {
    enabled?: boolean;
    prefer_cheapest_for_easy?: boolean;
    dynamic_schema_pruning?: boolean;
    tool_output_compression?: boolean;
  }) =>
    req<{ ok: boolean; stats: TokenSavingsStats }>("/api/telemetry/token-savings", {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  stewardStatus: () =>
    req<{ ok: boolean; status: import("./types").StewardStatusResponse }>("/api/steward/status"),
  stewardConfigure: (patch: Partial<import("./types").StewardStatusResponse["config"]>) =>
    req<{ ok: boolean; status: import("./types").StewardStatusResponse }>("/api/steward/config", {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  stewardSweep: (body?: { kind?: string; workspace_path?: string; force?: boolean }) =>
    req<{ ok: boolean; status: import("./types").StewardStatusResponse; results?: Record<string, unknown> }>(
      "/api/steward/sweep",
      {
        method: "POST",
        body: JSON.stringify(body || { kind: "all", force: true }),
      }
    ),
  stewardApproveProposal: (proposalId: string) =>
    req<{ ok: boolean; error?: string }>(`/api/steward/proposals/${encodeURIComponent(proposalId)}/approve`, {
      method: "POST",
    }),
  stewardDismissProposal: (proposalId: string) =>
    req<{ ok: boolean; error?: string }>(`/api/steward/proposals/${encodeURIComponent(proposalId)}/dismiss`, {
      method: "POST",
    }),
  stewardUndoAction: (actionId: string) =>
    req<{ ok: boolean; restored?: string[]; error?: string }>(
      `/api/steward/actions/${encodeURIComponent(actionId)}/undo`,
      { method: "POST" }
    ),
  stewardAckHandover: () =>
    req<{ ok: boolean; handover: import("./types").StewardHandoverBrief | null }>("/api/steward/handover/ack", {
      method: "POST",
    }),
  userTwinStatus: () =>
    req<{ ok: boolean; status: import("./types").UserTwinStatusResponse }>("/api/steward/user-twin"),
  userTwinManage: (body: {
    action: "add" | "pin" | "unpin" | "forget" | "reset";
    id?: string;
    text?: string;
    domain?: string;
    pinned?: boolean;
  }) =>
    req<{ ok: boolean; status: import("./types").UserTwinStatusResponse }>("/api/steward/user-twin/rules", {
      method: "POST",
      body: JSON.stringify(body),
    }),
};
