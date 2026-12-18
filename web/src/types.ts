export type TrustMode = "plan" | "supervised" | "full_auto";
export type ThemeId = "obsidian" | "midnight" | "paper" | "sakura";
export type NavSection = "chat" | "runs" | "automations" | "memory" | "mcp" | "studio";
export type InspectorTab = "artifacts" | "runs" | "vision";

export interface ThreadSummary {
  id: string;
  title: string;
  workspace_path: string;
  trust_mode: TrustMode;
  pinned: boolean;
  message_count?: number;
  created_at: string;
  updated_at: string;
}

export interface ToolTrace {
  trace_id: string;
  tool_name: string;
  status: "running" | "ok" | "err" | string;
  args_preview: string;
  summary: string;
  output_preview: string;
  duration_ms: number;
  ts?: number;
}

export interface ChatMessage {
  id?: number | string;
  thread_id?: string;
  role: "user" | "assistant" | "system";
  content: string;
  text?: string;
  pose?: string | null;
  mood?: string | null;
  subvocal?: string;
  provider?: string;
  model?: string;
  used_vision?: boolean;
  tool_traces?: ToolTrace[];
  attachments?: Array<{ kind: string; name?: string; path?: string; data_url?: string }>;
  created_at?: string;
  ts?: string | number;
}

export interface ThreadArtifact {
  id?: number | string;
  thread_id?: string;
  kind: string;
  title: string;
  language: string;
  file_path: string;
  content: string;
  created_at?: string;
}

export interface ProviderCatalogEntry {
  id: string;
  label: string;
  protocol: string;
  base_url: string;
  configured: boolean;
  models: string[];
  model_options?: Array<{ id: string; label: string; tier?: string }>;
}

export interface ApprovalCard {
  approval_id: string;
  tool_name: string;
  arguments_preview: string;
  risk: string;
  expires_at?: number;
}

export interface SubagentInfo {
  id: string;
  role: string;
  task: string;
  workspace_path: string;
  status: string;
  output: string;
  error: string;
  tool_calls: number;
  created_at: number;
  finished_at?: number | null;
}

export interface AutomationItem {
  id: number;
  name: string;
  trigger_type: string;
  trigger_config: Record<string, unknown>;
  action_prompt: string;
  enabled: boolean;
  last_run_at: string;
  last_status: string;
  last_output: string;
  run_count: number;
}

export interface SkillItem {
  slug: string;
  name: string;
  description: string;
  triggers: string[];
  instructions: string;
  path?: string;
}

export interface McpPreset {
  id: string;
  name: string;
  description: string;
  command: string;
  args: string[];
  env_keys?: string[];
}

export interface McpServerInfo {
  name: string;
  command: string;
  args: string[];
  enabled: boolean;
  connected?: boolean;
  tool_count?: number;
}

export interface CompanionRuntimeState {
  mood: string;
  personality: string;
  outfit: string;
  trust_mode: TrustMode;
  dnd_mode: boolean;
  compact_overlay_mode: boolean;
  privacy_mode: boolean;
  snark_locked: boolean;
  active_thread_id: string;
  active_workspace_path: string;
}
