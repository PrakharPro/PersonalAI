import type { AutomationItem, SkillItem, ThreadSummary, TrustMode } from "./types";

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
  threadMessages: (id: string) =>
    req<{ ok: boolean; messages: unknown[] }>(`/api/threads/${encodeURIComponent(id)}/messages`),
  threadArtifacts: (id: string) =>
    req<{ ok: boolean; artifacts: unknown[] }>(`/api/threads/${encodeURIComponent(id)}/artifacts`),
  sendChat: (payload: Record<string, unknown>) =>
    req<{ ok: boolean; thread_id: string }>("/api/chat/send", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  sendApproval: (approval_id: string, decision: "approve" | "deny") =>
    req<{ ok: boolean }>("/api/chat/approval", {
      method: "POST",
      body: JSON.stringify({ approval_id, decision }),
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
  getRuns: () =>
    req<{ ok: boolean; subagents: unknown[]; project_runs: unknown[]; shell_jobs: unknown[] }>("/api/runs"),
  cancelRun: (id: string) =>
    req<{ ok: boolean }>(`/api/runs/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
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
};
