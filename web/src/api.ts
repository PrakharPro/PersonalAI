import type {
  AttachmentMeta,
  AutomationItem,
  MergeQueueState,
  ProjectRunInfo,
  RsiBacklogItem,
  RsiCampaignInfo,
  RsiRunInfo,
  ShellJobInfo,
  SkillItem,
  SubagentInfo,
  ThreadSummary,
  TrustMode,
  WorkerJobInfo,
} from "./types";

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    const txt = await res.text().catch(() => "");
    throw new Error(`HTTP ${res.status}: ${txt || res.statusText}`);
  }
  return (await res.json()) as T;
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

export interface GitStatusResponse {
  ok: boolean;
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

export const api = {
  bootstrap: () => req<Record<string, unknown>>("/api/bootstrap"),
  listThreads: () => req<{ ok: boolean; threads: ThreadSummary[] }>("/api/threads"),
  createThread: (payload: { title?: string; workspace_path?: string; trust_mode?: TrustMode }) =>
    req<{ ok: boolean; thread: ThreadSummary }>("/api/threads", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateThread: (id: string, patch: Partial<ThreadSummary>) =>
    req<{ ok: boolean; thread: ThreadSummary }>(`/api/threads/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteThread: (id: string) =>
    req<{ ok: boolean }>(`/api/threads/${encodeURIComponent(id)}`, { method: "DELETE" }),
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
  sendApproval: (approval_id: string, decision: "approve" | "deny", thread_id?: string) =>
    req<{ ok: boolean; decision?: string }>("/api/chat/approval", {
      method: "POST",
      body: JSON.stringify({ approval_id, decision, ...(thread_id ? { thread_id } : {}) }),
    }),
  setTrustMode: (trust_mode: TrustMode) =>
    req<{ ok: boolean; trust_mode: TrustMode }>("/api/trust", {
      method: "POST",
      body: JSON.stringify({ trust_mode }),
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
    req<{ ok: boolean; memories: unknown[]; diary: unknown[]; open_loops: unknown[]; activity: unknown[] }>(
      `/api/memory${q ? `?q=${encodeURIComponent(q)}` : ""}`
    ),
  deleteMemory: (id: number) => req<{ ok: boolean }>(`/api/memory/${id}`, { method: "DELETE" }),
  getRuns: () => req<RunsResponse>("/api/runs"),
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
    req<{ ok: boolean }>(`/api/automations/${id}/run`, { method: "POST" }),
  listSkills: () => req<{ ok: boolean; skills: SkillItem[] }>("/api/skills"),
  createSkill: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; skill: SkillItem }>("/api/skills", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteSkill: (slug: string) =>
    req<{ ok: boolean }>(`/api/skills/${encodeURIComponent(slug)}`, { method: "DELETE" }),
  getMcp: () => req<{ ok: boolean; servers: unknown[]; presets: unknown[] }>("/api/mcp"),
  installMcpPreset: (preset_id: string, env?: Record<string, string>) =>
    req<{ ok: boolean }>("/api/mcp/install", {
      method: "POST",
      body: JSON.stringify({ preset_id, env }),
    }),
  deleteMcp: (name: string) =>
    req<{ ok: boolean }>(`/api/mcp/${encodeURIComponent(name)}`, { method: "DELETE" }),
  updateSettings: (payload: Record<string, unknown>) =>
    req<{ ok: boolean }>("/api/settings", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  contextWindows: () => req<{ ok: boolean; windows: Array<{ process: string; title: string }> }>("/api/context/windows"),
  contextTabs: () => req<{ ok: boolean; tabs: Array<{ id?: string; title?: string; url?: string }> }>("/api/context/tabs"),
  contextFiles: (dir = "", q = "") =>
    req<{ ok: boolean; dir: string; files: Array<{ name: string; path: string; is_dir: boolean }> }>(
      `/api/context/files?dir=${encodeURIComponent(dir)}&q=${encodeURIComponent(q)}`
    ),
  gitStatus: () => req<GitStatusResponse>("/api/git/status"),
  gitPush: async (message?: string): Promise<GitPushResponse> => {
    const res = await fetch("/api/git/push", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(message ? { message } : {}),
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
};
