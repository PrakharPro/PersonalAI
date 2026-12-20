export type TrustMode = "plan" | "supervised" | "full_auto";
export type ThemeId = "obsidian" | "midnight" | "daylight";
export type NavSection = "chat" | "runs" | "capabilities" | "memory";
export type CapabilitiesTab = "skills" | "mcp" | "automations" | "workflows";
export type SettingsTab = "general" | "providers" | "voice" | "companion";
export type CanvasMode = "preview" | "code" | "edit" | "diff";
export type RunFilterKind = "all" | "active" | "teams" | "subagents" | "project_runs" | "shell_jobs" | "worker_jobs" | "rsi_runs";

export interface PyWebViewWindowState {
  frameless?: boolean;
  maximized?: boolean;
  pinned?: boolean;
}

export interface PyWebViewHostApi {
  minimize?: () => Promise<unknown> | void;
  toggle_maximize?: () => Promise<PyWebViewWindowState | unknown> | void;
  close_or_hide?: () => Promise<unknown> | void;
  hide_to_tray?: () => Promise<unknown> | void;
  toggle_always_on_top?: (pinned?: boolean) => Promise<PyWebViewWindowState | boolean | unknown> | boolean;
  is_frameless?: () => Promise<boolean> | boolean;
  get_window_state?: () => Promise<PyWebViewWindowState> | PyWebViewWindowState;
  start_drag?: () => Promise<unknown> | void;
}

declare global {
  interface Window {
    pywebview?: {
      api?: PyWebViewHostApi;
    };
  }
}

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

export interface ThreadSearchHit {
  thread_id: string;
  thread_title: string;
  message_id?: number | string;
  role: string;
  snippet: string;
  created_at: string;
}

export interface AttachmentMeta {
  id?: string;
  kind: "image" | "file" | string;
  name: string;
  mime?: string;
  size?: number;
  width?: number;
  height?: number;
  window_title?: string;
  path?: string;
  url?: string;
  preview_url?: string;
  data_url?: string;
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
  stream_id?: string;
  role: "user" | "assistant" | "system";
  content: string;
  text?: string;
  pose?: string | null;
  mood?: string | null;
  subvocal?: string;
  thinking?: string;
  source?: string;
  provider?: string;
  model?: string;
  used_vision?: boolean;
  cancelled?: boolean;
  tool_traces?: ToolTrace[];
  attachments?: AttachmentMeta[];
  status?: "sending" | "sent" | "error";
  error?: string;
  created_at?: string;
  ts?: string | number;
}

export interface ThreadArtifact {
  id?: number | string;
  thread_id?: string;
  kind: "code" | "diff" | "html" | "react" | "mermaid" | "svg" | "markdown" | "image" | string;
  title: string;
  language: string;
  file_path: string;
  content: string;
  preview_url?: string;
  version?: number;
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

export interface ApprovalDetail {
  label: string;
  value: string;
}

export type ApprovalOutcome = "approved" | "denied" | "expired" | "superseded" | "stale";

export interface ApprovalRequestPayload {
  approval_id: string;
  tool_name: string;
  title: string;
  summary: string;
  details: ApprovalDetail[];
  risk: "low" | "medium" | "high" | string;
  expires_in_s: number;
  thread_id?: string;
  ts?: number;
  received_at_ms?: number;
  status?: "pending" | "submitting" | "settled";
  outcome?: ApprovalOutcome | string;
  reason?: string;
  error?: string;
  after_message_count?: number;
}

export type ApprovalCard = ApprovalRequestPayload;

export interface RunTimelineAnchor {
  runId: string;
  afterMessageCount: number;
  linkedAtMs: number;
}

export interface SubagentInfo {
  id: string;
  role: string;
  task: string;
  workspace_path: string;
  worktree_path?: string;
  branch_name?: string;
  diff_stat?: string;
  changed_files?: string[];
  status: string;
  output: string;
  error: string;
  tool_calls: number;
  thread_id?: string;
  created_at: number;
  finished_at?: number | null;
  cancellable?: boolean;
}

export interface ProjectRunInfo {
  id: number | string;
  run_id?: number | string;
  project_id?: number;
  slug?: string;
  task?: string;
  summary?: string;
  status: string;
  index?: number;
  phase?: string;
  changed_files?: string[];
  thread_id?: string;
  created_at?: string | number;
  updated_at?: string | number;
  finished_at?: string | number | null;
  error?: string;
  cancellable?: boolean;
}

export interface ShellJobInfo {
  task_id: string;
  command: string;
  shell?: string;
  cwd?: string;
  status: "running" | "completed" | "failed" | "killed" | string;
  pid?: number | null;
  returncode?: number | null;
  exit_code?: number | null;
  stdout_tail?: string;
  stderr_tail?: string;
  lines_tail?: string[];
  thread_id?: string;
  started_at?: number;
  finished_at?: number | null;
  cancellable?: boolean;
}

export interface WorkerJobInfo {
  id?: number | string;
  job_id: number | string;
  job_type: string;
  title?: string;
  status: "queued" | "running" | "completed" | "succeeded" | "failed" | "cancelled" | "requeued" | string;
  summary?: string;
  result_summary?: string;
  error?: string;
  duration_ms?: number;
  thread_id?: string;
  created_at?: string | number;
  updated_at?: string | number;
  cancellable?: boolean;
}

export interface RsiRunInfo {
  id?: number | string;
  run_id: number | string;
  status:
    | "queued"
    | "diagnosing"
    | "planning"
    | "building"
    | "verifying"
    | "queued_for_merge"
    | "merging"
    | "ready_to_merge"
    | "merged"
    | "rejected"
    | "failed"
    | "rolled_back"
    | "cancelled"
    | "running"
    | "succeeded"
    | string;
  phase?: string;
  summary?: string;
  diff_stat?: string;
  error?: string;
  slug?: string;
  builder_backend?: string;
  campaign_id?: number | null;
  score_before?: number | null;
  score_after?: number | null;
  thread_id?: string;
  created_at?: string | number;
  updated_at?: string | number;
  cancellable?: boolean;
}

export interface RsiCampaignInfo {
  id: number;
  campaign_id?: number;
  goal: string;
  status: string;
  trigger_source?: string;
  max_parallel?: number;
  total_runs?: number;
  completed_runs?: number;
  merged_runs?: number;
  failed_runs?: number;
  run_ids?: number[];
  created_at?: string;
  updated_at?: string;
}

export interface RsiBacklogItem {
  id: number;
  title: string;
  description?: string;
  source?: string;
  priority: number;
  status: string;
  target_files?: string[];
  linked_run_id?: number | null;
  created_at?: string;
  updated_at?: string;
}

export interface MergeQueueState {
  queued_run_ids: number[];
  merging_run_id: number | null;
  merged_run_ids: number[];
  pending_restart: boolean;
}

export interface AgentTodoItem {
  id: string;
  content: string;
  status: "pending" | "in_progress" | "done" | "blocked" | string;
  priority?: string;
}

export interface ActivityStatus {
  kind: string;
  label: string;
  detail: string;
  ts?: number;
}

export interface StreamingTurn {
  streamId: string;
  text: string;
  thinking: string;
}

export interface QueuedPrompt {
  id: string;
  text: string;
  include_vision?: boolean;
  attachments?: AttachmentMeta[];
  context_refs?: string[];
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
  builtin?: boolean;
}

export interface McpPreset {
  id: string;
  name: string;
  description: string;
  command: string;
  args: string[];
  env_keys?: string[];
  category?: string;
  popular?: boolean;
}

export interface McpServerInfo {
  name: string;
  command: string;
  args: string[];
  enabled: boolean;
  connected?: boolean;
  tool_count?: number;
}

export interface MemoryRecordItem {
  id: number;
  category: string;
  content: string;
  importance?: number;
  pinned?: boolean | number;
  provenance?: string;
  metadata?: Record<string, unknown> | string | null;
  created_at?: string | number;
  last_accessed_at?: string | number;
}

export interface OpenLoopItem {
  id: number;
  topic?: string;
  summary?: string;
  content?: string;
  priority?: number;
  status?: string;
  created_at?: string | number;
}

export interface PersonaSettingsState {
  assistant_name?: string;
  user_name?: string;
  user_honorific?: string;
  relationship_dynamic?: string;
  persona_intensity?: string;
  outfit_roleplay_strength?: string;
  allow_emotes?: boolean;
  response_length?: string;
  proactivity_level?: number;
  custom_instructions?: string;
  fast_model?: string;
  agent_model?: string;
  voice_enabled?: boolean;
  voice_hotkey?: string;
  voice_rate?: number;
  voice_pitch?: number;
  [key: string]: unknown;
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

export interface WorkspaceTreeEntry {
  name: string;
  path: string;
  is_dir: boolean;
  size: number;
  children?: WorkspaceTreeEntry[];
}

export interface KnowledgeFolder {
  id: number | string;
  path: string;
  label: string;
  kind: "workspace" | "docs" | string;
  created_at?: string;
}

export interface KnowledgeSearchHit {
  file_path: string;
  root_path?: string;
  scope?: string;
  kind?: string;
  symbol?: string;
  start_line?: number;
  end_line?: number;
  content: string;
  score?: number;
}

export interface KnowledgeStatus {
  files?: number;
  file_count?: number;
  chunks?: number;
  chunk_count?: number;
  folders?: KnowledgeFolder[];
  indexing?: boolean;
  [key: string]: unknown;
}

export interface TeamMemberInfo {
  name: string;
  role: string;
  status: string;
  summary?: string;
  worktree_path?: string;
  changed_files?: string[];
  diff_stat?: string;
  error?: string;
}

export interface TeamBoardMessage {
  seq?: number;
  sender?: string;
  member_name?: string;
  role?: string;
  text?: string;
  content?: string;
  created_at?: string | number;
}

export interface TeamRunInfo {
  id?: string;
  run_id?: string;
  goal: string;
  mode: "parallel_swarm" | "pipeline" | "debate_review" | string;
  status: string;
  workspace_path?: string;
  thread_id?: string;
  members?: TeamMemberInfo[];
  board?: TeamBoardMessage[];
  final_summary?: string;
  error?: string;
  created_at?: string | number;
  finished_at?: string | number | null;
}

export type WorkflowNodeKind = "prompt" | "shell" | "python" | "web_fetch" | "research" | "canvas" | "notify";

export interface WorkflowNodeDef {
  id: string;
  label: string;
  kind: WorkflowNodeKind | string;
  config: Record<string, unknown>;
  if_contains?: string;
  on_error?: "stop" | "continue" | string;
}

export interface WorkflowDef {
  id: string;
  name: string;
  description?: string;
  nodes: WorkflowNodeDef[];
  created_at?: string;
  updated_at?: string;
}

export interface WorkflowStepRunInfo {
  node_id: string;
  label?: string;
  status: "pending" | "running" | "completed" | "failed" | "skipped" | string;
  output_preview?: string;
  output?: string;
  duration_ms?: number;
  error?: string;
}

export interface WorkflowRunInfo {
  id?: string;
  run_id?: string;
  workflow_id: string;
  workflow_name?: string;
  status: string;
  steps?: WorkflowStepRunInfo[];
  started_at?: string | number;
  finished_at?: string | number | null;
  error?: string;
}

export interface VoicePresetInfo {
  id: string;
  label: string;
  voice?: string;
  rate?: string;
  pitch?: string;
  style?: string;
}
