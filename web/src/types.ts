export type TrustMode = "plan" | "supervised" | "full_auto";
export type ThemeId = "obsidian" | "midnight" | "daylight";
export type NavSection = "command" | "chat" | "runs" | "capabilities" | "memory" | "celestia";
export type CelestiaTab = "throne" | "conclaves" | "parliament" | "tot" | "foresight" | "evolver" | "arena" | "ouroboros";
export type CapabilitiesTab = "skills" | "mcp" | "automations" | "workflows" | "forge" | "apps";
export type SettingsTab = "general" | "providers" | "voice" | "companion" | "remote";
export type CanvasMode = "preview" | "code" | "edit" | "diff";
export type RunFilterKind = "all" | "active" | "missions" | "plans" | "analytics" | "teams" | "subagents" | "project_runs" | "shell_jobs" | "worker_jobs" | "rsi_runs";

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
  shade_meta?: ShadeMessageMeta;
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
  failure_analysis?: RsiFailureAnalysis | null;
}

export interface RsiFailureAnalysis {
  category: string;
  category_label: string;
  verdict_type: "real_defect" | "false_positive_or_transient" | "not_required" | "user_action" | "policy_guard" | string;
  verdict_badge: string;
  plain_explanation: string;
  evidence_points: string[];
  will_retry: boolean;
  retry_status: string;
  retry_plan: string;
  backlog_id?: number | null;
  backlog_status?: string | null;
  strikes: number;
  max_strikes: number;
  raw_error?: string;
}

export interface RsiBundleStep {
  index: number;
  backlog_id?: number | null;
  slug: string;
  title: string;
  track?: string;
  files_in_scope?: string[];
  commit_sha?: string;
  status: "pending" | "in_progress" | "done" | "salvaged" | "requeued" | "failed" | string;
}

export interface RsiBundleInfo {
  bundle_size: number;
  bundle_kind?: "feature_capsule" | "sweep_pack" | "single" | string;
  primary_track?: string;
  backlog_ids?: number[];
  salvaged_count?: number | null;
  ratcheted_count?: number;
  steps?: RsiBundleStep[];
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
  failure_analysis?: RsiFailureAnalysis | null;
  bundle?: RsiBundleInfo | null;
}

export interface RsiFailureAnalysis {
  category: string;
  category_label: string;
  verdict_type: "real_defect" | "false_positive_or_transient" | "not_required" | "user_action" | "policy_guard" | string;
  verdict_badge: string;
  plain_explanation: string;
  evidence_points: string[];
  will_retry: boolean;
  retry_status: string;
  retry_plan: string;
  backlog_id?: number | null;
  backlog_status?: string | null;
  strikes: number;
  max_strikes: number;
  raw_error?: string;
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
  shade_meta?: ShadeMessageMeta;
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

export interface MissionInfo {
  id: number | string;
  name: string;
  goal: string;
  objective_criteria?: string;
  workspace_path?: string;
  cadence_s?: number;
  status: "active" | "paused" | "completed" | string;
  scratchpad_md?: string;
  run_count?: number;
  last_run_at?: string;
  next_run_at?: string;
  created_at?: string;
}

export interface MissionFinding {
  id: number | string;
  mission_id: number | string;
  urgency: "actionable" | "important" | "info" | string;
  title: string;
  summary: string;
  artifact_html?: string;
  created_at?: string;
  acknowledged?: boolean | number;
}

export interface ForgedToolInfo {
  name: string;
  description: string;
  parameters?: Record<string, unknown>;
  tier?: string;
  enabled: boolean;
  code?: string;
  call_count?: number;
  error_count?: number;
  avg_ms?: number;
  created_at?: string;
}

export interface ExperienceFix {
  id: number;
  error_signature: string;
  tool_name?: string;
  workspace_scope?: string;
  root_cause?: string;
  winning_fix: string;
  success_count?: number;
  last_seen_at?: string;
}

export interface ExperiencePlaybook {
  id: number;
  title: string;
  trigger_pattern?: string;
  workspace_scope?: string;
  steps?: string[];
  steps_json?: string;
  summary?: string;
  success_count?: number;
  avg_duration_ms?: number;
}

export interface GraphNode {
  id: number | string;
  name: string;
  kind: string;
  description?: string;
  weight?: number;
}

export interface GraphEdge {
  id?: number | string;
  source_id: number | string;
  target_id: number | string;
  source_name?: string;
  target_name?: string;
  relation: string;
  evidence?: string;
  weight?: number;
}

export interface GraphSnapshot {
  nodes: GraphNode[];
  edges: GraphEdge[];
  stats?: {
    total_fixes?: number;
    total_playbooks?: number;
    total_nodes?: number;
    total_edges?: number;
  };
}

export interface CheckpointInfo {
  id: string;
  checkpoint_id?: string;
  workspace_path?: string;
  label?: string;
  source?: string;
  file_count?: number;
  total_bytes?: number;
  created_at?: string | number;
}

export interface CommandCenterOverview {
  ok: boolean;
  missions: MissionInfo[];
  findings: MissionFinding[];
  forged_tools: ForgedToolInfo[];
  checkpoints: CheckpointInfo[];
  experience_stats: {
    total_fixes?: number;
    total_playbooks?: number;
    total_nodes?: number;
    total_edges?: number;
  };
  recent_fixes: ExperienceFix[];
  knowledge_status: KnowledgeStatus;
  active_teams: TeamRunInfo[];
  workflows: WorkflowDef[];
  vitals: {
    mood?: string;
    trust_mode?: string;
    workspace?: string;
    cpu_percent?: number;
    ram_percent?: number;
  };
}

export interface CouncilResult {
  consensus_md?: string;
  agreement_score?: number;
  key_agreements?: string[];
  dissent_and_risks?: string[];
  seat_outputs?: Array<Record<string, unknown>>;
  html_report?: string;
}

export interface RecallSnapshot {
  id: number;
  kind: "window" | "browser" | "clipboard" | "terminal" | "ocr" | "note" | string;
  app_name?: string;
  window_title?: string;
  url?: string;
  content: string;
  created_at?: string | number;
}

export interface RecallSummary {
  total_snapshots?: number;
  by_kind?: Record<string, number>;
  top_apps?: Array<{ app?: string; app_name?: string; count?: number } | [string, number]>;
  top_domains?: Array<{ domain?: string; count?: number } | [string, number]>;
  recent_highlights?: string[];
}

export interface MiniAppInfo {
  slug: string;
  title: string;
  description?: string;
  icon?: string;
  category?: string;
  html?: string;
  state?: Record<string, unknown>;
  updated_at?: string;
}

export interface PlanTask {
  id: string;
  title: string;
  prompt?: string;
  depends_on?: string[];
  status: "pending" | "running" | "completed" | "failed" | "skipped" | string;
  attempts?: number;
  max_retries?: number;
  output_preview?: string;
  error?: string;
  duration_ms?: number;
}

export interface PlanMilestone {
  id: string;
  title: string;
  acceptance_criteria?: string;
  status?: string;
  tasks: PlanTask[];
}

export interface GoalPlan {
  id: string;
  title: string;
  goal: string;
  workspace_path?: string;
  status: string;
  milestones: PlanMilestone[];
  replan_count?: number;
  created_at?: string;
  updated_at?: string;
}

export interface TelemetryAnalytics {
  total_turns: number;
  total_cost_usd: number;
  total_input_tokens: number;
  total_cached_tokens: number;
  total_output_tokens: number;
  cache_hit_rate: number;
  avg_ttft_ms: number;
  avg_total_ms: number;
  success_rate: number;
  by_provider: Array<{
    provider: string;
    turns: number;
    avg_ttft_ms: number;
    avg_total_ms?: number;
    cost_usd?: number;
    total_cost_usd?: number;
    success_rate?: number;
  }>;
  by_task_kind: Array<{
    task_kind: string;
    turns: number;
    avg_ttft_ms?: number;
    cost_usd?: number;
    total_cost_usd?: number;
  }>;
  recent_turns?: Array<Record<string, unknown>>;
}

export interface RemoteBridgeInfo {
  mobile_url?: string;
  lan_ip?: string;
  port?: number;
  pairing_token?: string;
  qr_svg?: string;
  telegram_configured?: boolean;
  discord_configured?: boolean;
  polling_active?: boolean;
  allowed_chats_count?: number;
  enabled?: boolean;
}

export interface CelestiaTreeNode {
  id: string;
  title: string;
  strategy?: string;
  proposal?: string;
  code_snippet?: string;
  score: number;
  scores?: Record<string, number>;
  pruned?: boolean;
  verification_ok?: boolean | null;
  verification_output?: string;
  depth?: number;
  parent_id?: string | null;
}

export interface CelestiaTreeRun {
  run_id: string;
  problem: string;
  winner_id?: string;
  confidence?: number;
  synthesis_md?: string;
  nodes?: CelestiaTreeNode[];
  edges?: Array<{ from?: string; to?: string; source?: string; target?: string }>;
  html_report?: string;
  duration_ms?: number;
  created_at?: string | number;
}

export interface ArenaRunResult {
  run_id: string;
  target: string;
  kind?: string;
  confidence?: number;
  verdict: "HARDENED" | "CONDITIONAL" | "VULNERABLE" | string;
  blue_defense?: string;
  red_attack?: string;
  blue_summary?: string;
  red_summary?: string;
  blue_team?: Record<string, unknown> | string;
  red_team?: Record<string, unknown> | string;
  vulnerabilities?: string[];
  hardening_patches?: string[];
  summary_md?: string;
  probe_passed?: boolean | null;
  probe_output?: string;
  html_report?: string;
  duration_ms?: number;
  created_at?: string | number;
}

export interface ForesightPrediction {
  id: string;
  action_kind: string;
  title: string;
  rationale: string;
  confidence: number;
  signals?: string[];
  prompt_payload?: string;
  route_hint?: string;
}

export interface ForesightWeight {
  action_kind: string;
  weight: number;
  accepted: number;
  dismissed: number;
}

export interface PromptGenome {
  id: number;
  domain: string;
  generation: number;
  parent_id?: number | null;
  prompt_text: string;
  mutation_notes?: string;
  fitness_score: number;
  win_rate?: number;
  avg_tokens?: number;
  is_champion?: boolean | number;
  created_at?: string;
}

export interface EvolverStatus {
  champions: PromptGenome[];
  lineage_by_domain: Record<string, PromptGenome[]>;
  recent_runs: Array<Record<string, unknown>>;
  total_generations: number;
}

export interface OuroborosOverview {
  ok?: boolean;
  ouroboros: {
    enabled?: boolean;
    running?: boolean;
    cadence_s?: number;
    total_cycles?: number;
    last_cycle?: Record<string, unknown> | null;
    recent_cycles?: Array<Record<string, unknown>>;
    cumulative?: {
      facts_linked?: number;
      domains_evolved?: number;
      skills_synthesized?: number;
      issues_healed?: number;
    };
  };
  immune: {
    health_score?: number;
    status?: string;
    last_check?: Record<string, unknown> | null;
    total_healed?: number;
    recent_incidents?: Array<Record<string, unknown>>;
    error_clusters?: Array<Record<string, unknown>>;
  };
  governor: {
    mode?: "apex" | "balanced" | "eco" | "survival_offline" | string;
    daily_budget_usd?: number;
    daily_spend_usd?: number;
    cache_hits?: number;
    cache_misses?: number;
    est_usd_saved?: number;
    survival_active?: boolean;
    provider_limits?: Record<string, unknown>;
  };
  sentinel: {
    latest?: {
      run_id?: string;
      score?: number;
      delta_score?: number;
      regression_detected?: boolean;
      passed?: number;
      total?: number;
      probes?: Array<{ name: string; ok: boolean; detail?: string; duration_ms?: number }>;
      ts?: string;
    } | null;
    trend?: Array<{ run_id?: string; score: number; passed?: number; total?: number; ts?: string }>;
    runs?: Array<Record<string, unknown>>;
  };
  darwinian?: {
    open_backlog_count?: number;
    open_backlog?: Array<{
      id?: number;
      title?: string;
      priority?: number;
      source?: string;
      status?: string;
      occurrence_count?: number;
    }>;
    recent_rsi_runs?: Array<{
      id?: number;
      title?: string;
      slug?: string;
      status?: string;
      error?: string;
      failure_analysis?: RsiFailureAnalysis | null;
      builder_backend?: string;
      ts?: string;
    }>;
    recent_arena?: Array<{
      id?: string;
      target?: string;
      verdict?: string;
      probe_passed?: boolean | null;
      confidence?: number;
    }>;
    work_pulses_count?: number;
    political_pulses_count?: number;
    auto_merge_verified_rsi?: boolean;
    last_royal_tribunal?: Array<{
      run_id?: number;
      title?: string;
      decision?: string;
      changed_files_count?: number;
      added_lines?: number;
      reason?: string;
    }>;
    rag_chunks?: number;
    rag_files?: number;
    conveyor?: ArchitectConveyorStatus | null;
    athena?: AthenaStatusSnapshot | null;
  };
}

export interface ArchitectBlueprintItem {
  id?: number;
  title?: string;
  priority?: number;
  status?: "open" | "in_progress" | "blocked" | "resolved" | "dismissed" | string;
  source?: string;
  domain?: "celestia" | "kiri_core" | string;
  track?: "cognitive_intelligence" | "new_instruments" | "synaptogenesis" | "feature" | "iq_gauntlet" | "wiring_polish" | "monolith_split" | string;
  proposer_name?: string;
  athena_score?: number | null;
  files_in_scope?: string[];
  has_blueprint?: boolean;
  strikes?: number;
  max_strikes?: number;
  last_error?: string;
  linked_run_id?: number | null;
  updated_at?: string;
}

export interface ArchitectConveyorStatus {
  enabled: boolean;
  auto_refill: boolean;
  auto_drain: boolean;
  auto_drain_active?: boolean;
  architect_shade_id: string;
  architect_shade_name?: string;
  scope_mode: "celestia_first" | "celestia_only" | "balanced" | string;
  low_watermark: number;
  high_watermark: number;
  max_parallel_per_wave: number;
  max_item_strikes?: number;
  max_consecutive_failed_waves?: number;
  architect_busy?: boolean;
  drainer_busy?: boolean;
  open_count?: number;
  in_progress_count?: number;
  blocked_count?: number;
  celestia_open_count?: number;
  kiri_core_open_count?: number;
  active_wave_campaign_id?: number | null;
  active_wave_backlog_ids?: number[];
  blueprints_stocked_total?: number;
  waves_launched_total?: number;
  upgrades_merged_total?: number;
  items_quarantined_total?: number;
  consecutive_failed_waves?: number;
  circuit_breaker_tripped?: boolean;
  circuit_breaker_reason?: string;
  last_architect_sweep_at?: string | null;
  last_architect_summary?: string;
  last_wave_at?: string | null;
  last_wave_summary?: string;
  pile_items?: ArchitectBlueprintItem[];
}

export interface AthenaDirective {
  id: string;
  text: string;
  source?: string;
  created_at?: string;
}

export interface AthenaSummitPitch {
  speaker_id: string;
  speaker_name: string;
  pitch_dialogue: string;
  title?: string;
  track?: "cognitive_intelligence" | "new_instruments" | "synaptogenesis" | "feature" | "iq_gauntlet" | "wiring_polish" | "monolith_split" | string;
  verdict: "APPROVED" | "DEFERRED" | "REJECTED" | string;
  score?: number;
  athena_response?: string;
  queued_backlog_id?: number | null;
  files_in_scope?: string[];
}

export interface AthenaSummitRecord {
  id: string;
  created_at: string;
  trigger?: string;
  user_pitch?: string;
  opening_statement?: string;
  closing_decree?: string;
  track_quotas?: Record<string, number>;
  health_score?: number;
  approved_count: number;
  deferred_count: number;
  rejected_count: number;
  pitches: AthenaSummitPitch[];
}

export interface AthenaPRReviewRecord {
  decision: "APPROVED" | "REQUEST_CHANGES" | string;
  approved?: boolean;
  overall_score: number;
  scores: Record<string, number>;
  track: string;
  net_non_test_loc: number;
  static_passed: boolean;
  static_violations?: string[];
  summary: string;
  blocking_issues?: string[];
  repair_instructions?: string[];
  run_id?: number | null;
  title?: string;
  slug?: string;
  reviewer?: string;
  reviewed_at?: string;
}

export interface AthenaCodebaseHealth {
  scanned_at?: string;
  health_score?: number;
  total_prod_files?: number;
  total_prod_loc?: number;
  monolith_threshold_loc?: number;
  monolith_count?: number;
  critical_monolith_count?: number;
  island_count?: number;
  monoliths?: Array<{ path: string; loc: number; severity: string; domain: string }>;
  island_candidates?: Array<{ symbol: string; kind: string; file: string; line: number; reason: string }>;
  shortcut_collisions?: Array<{ combo: string; files: string[] }>;
  route_collisions?: Array<{ method: string; path: string; count: number; files: string[] }>;
}

export interface AthenaStatusSnapshot extends Partial<ArchitectConveyorStatus> {
  entity_id?: string;
  name?: string;
  title?: string;
  enabled: boolean;
  auto_summit?: boolean;
  auto_drain: boolean;
  auto_drain_active?: boolean;
  summit_busy?: boolean;
  drainer_busy?: boolean;
  max_parallel_per_wave: number;
  max_frontend_per_wave?: number;
  active_slots?: number;
  max_slots?: number;
  min_review_score?: number;
  track_weights?: Record<string, number>;
  track_counts?: Record<string, number>;
  summits_convened_total?: number;
  blueprints_approved_total?: number;
  last_summit_at?: string | null;
  last_summit_summary?: string;
  latest_summit_summary?: string;
  directives?: AthenaDirective[];
  recent_summits?: AthenaSummitRecord[];
  recent_pr_reviews?: AthenaPRReviewRecord[];
  avg_pr_review_score?: number | null;
  evolution_fitness?: {
    gauntlet_score: number;
    avg_organ_degree?: number;
    synapse_density_pct: number;
    darwin_bench_score?: number | null;
    darwin_passed?: number;
    darwin_total?: number;
    darwin_l2_score?: number | null;
    darwin_l2_passed?: number;
    darwin_l2_total?: number;
    darwin_l3_score?: number | null;
    darwin_l3_passed?: number;
    darwin_l3_total?: number;
    darwin_l4_score?: number | null;
    darwin_l4_passed?: number;
    darwin_l4_total?: number;
    darwin_l5_score?: number | null;
    darwin_l5_passed?: number;
    darwin_l5_total?: number;
    darwin_l6_score?: number | null;
    darwin_l6_passed?: number;
    darwin_l6_total?: number;
    darwin_l7_score?: number | null;
    darwin_l7_passed?: number;
    darwin_l7_total?: number;
    darwin_l8_score?: number | null;
    darwin_l8_passed?: number;
    darwin_l8_total?: number;
    active_frontier_level?: number;
    unlocked_tier: number;
    passed_count?: number;
    total_probes?: number;
    active_synapses_count: number;
    total_organs: number;
  };
  codebase_health?: AthenaCodebaseHealth;
}

// v11 THE HEAVENLY PRINCIPLES, Five Living Shades, Conclave Chronicle & Token Optimizer
export interface ShadeMessageMeta {
  entity_id: string;
  shade_id: string;
  name: string;
  title: string;
  accent: string;
  medallion_url: string;
  sigil_id?: string;
  mood_state: string;
  status?: string;
  tier: string;
  mode?: "solo" | "multi_shade" | "decree" | "sovereign_solo" | "council";
  stance?: string;
  is_decree?: boolean;
  participating_shades?: string[];
}

export interface ChamberTurn {
  id: string;
  role: "user" | "assistant";
  entity_id?: string;
  content: string;
  stance?: string;
  mood_state?: string;
  model?: string;
  ts: string;
}

export interface ShadeMemory {
  id: string;
  ts: string;
  kind: "triumph" | "grievance" | "rivalry" | "redemption" | "edict" | string;
  weight: number;
  pinned?: boolean;
  count?: number;
  actors?: string[];
  summary: string;
}

export interface ShadeSoftCapSummary {
  steward: string;
  hard_cap: boolean;
  per_run_soft_cap_tokens: number;
  daily_soft_cap_tokens: number;
  effective_run_cap_tokens: number;
  effective_daily_cap_tokens: number;
  daily_used_tokens: number;
  daily_pct: number;
  last_run_tokens: number;
  runs_today: number;
  over_daily_soft_cap: boolean;
  approaching_soft_cap: boolean;
  advisories_count: number;
  active_dispensation?: {
    id: string;
    decision: string;
    essential_protected?: boolean;
    extra_run_tokens: number;
    extra_daily_tokens: number;
    runs_remaining: number;
    rationale: string;
  } | null;
}

export interface ShadeInfo {
  id: string;
  alias: string;
  name: string;
  title: string;
  accent: string;
  medallion_url: string;
  sigil_id: string;
  motto: string;
  voice_prompt: string;
  cognitive_bias: string;
  default_tier: string;
  current_tier: string;
  status: "active" | "censured" | "stripped" | "exiled" | string;
  mood_state: string;
  autonomy_paused: boolean;
  merit_score: number;
  pride: number;
  resentment: number;
  loyalty: number;
  error_streak: number;
  redemption_turns_left: number;
  authorities: string[];
  default_authorities: string[];
  effective_authorities?: string[];
  stripped_authorities: Record<string, string>;
  granted_authorities: string[];
  bonds: Record<string, number>;
  memories: ShadeMemory[];
  stats: Record<string, number>;
  soft_cap?: ShadeSoftCapSummary;
  sanctioned?: boolean;
  sanction?: { reason?: string; expires_epoch?: number; issued_by?: string } | null;
}

export interface TribunalEdict {
  id: string;
  ts: string;
  action: string;
  shade_id: string | null;
  authority?: string | null;
  transfer_to?: string | null;
  reason?: string;
  proclamation: string;
}

export interface TokenSavingsStats {
  enabled: boolean;
  prefer_cheapest_for_easy: boolean;
  dynamic_schema_pruning: boolean;
  tool_output_compression: boolean;
  turns_routed: number;
  tools_pruned_total: number;
  tokens_saved_routing: number;
  tokens_saved_schemas: number;
  tokens_saved_compression: number;
  total_tokens_saved: number;
  est_usd_saved: number;
  tier_distribution: Record<string, number>;
  available_packs?: string[];
}

export interface BlackboardItem {
  id: string;
  ts: string;
  kind: "finding" | "handoff" | "directive" | "warning" | "remediation" | string;
  author_id: string;
  target_shade_id?: string | null;
  title: string;
  body: string;
  priority: "low" | "normal" | "high" | "critical" | string;
  status: "open" | "claimed" | "resolved" | "superseded" | string;
  claimed_by?: string | null;
  resolution?: string;
  workspace_path?: string;
  checkpoint_id?: string | null;
  related_meeting_id?: string | null;
}

export interface AuditLedgerEntry {
  id: string;
  ts: string;
  shade_id: string;
  source: string;
  tool_name: string;
  authorities: string[];
  mutating: boolean;
  ok: boolean;
  denied: boolean;
  error?: string;
  args_preview?: string;
  summary?: string;
  workspace_path?: string;
  checkpoint_id?: string | null;
  meeting_id?: string | null;
  modified_paths?: string[];
  audited: boolean;
  audit_id?: string | null;
  verdict?: "clean" | "minor_misuse" | "confirmed_damage" | string | null;
}

export interface OversightReport {
  ok: boolean;
  audit_id: string;
  ts: string;
  trigger: string;
  actions_audited: number;
  findings_count: number;
  disciplined: Array<{
    offending_shade_id: string;
    severity: string;
    discipline_action: string;
    abused_authority?: string;
    damage_summary: string;
    checkpoint_id?: string | null;
    edict_id?: string | null;
  }>;
  remediations: Array<{
    offending_shade_id?: string | null;
    remediation_shades: string[];
    decree_id?: string;
    verdict?: string;
    ok: boolean;
    checkpoint_id?: string | null;
    macro_vitality?: boolean;
  }>;
  approved_accords: Array<{ meeting_id: string; decision?: string; rationale?: string }>;
  redemption_trials: Array<{ shade_id: string; passed: boolean }>;
  mediations: string[];
  status: "clean" | "disciplined" | "remediated" | string;
  duration_ms: number;
}

export interface CelestiaAutonomyStatus {
  enabled: boolean;
  daemon_active: boolean;
  running_oversight: boolean;
  running_pulse: boolean;
  oversight_cadence_s: number;
  shade_pulse_cadence_s: number;
  conclave_cadence_s: number;
  auto_approve_accords: boolean;
  auto_remediate: boolean;
  open_blackboard_count: number;
  unaudited_actions: number;
  pending_hp_accords: number;
  last_oversight?: OversightReport | null;
  last_shade_pulse?: Record<string, unknown> | null;
  last_conclave_pulse?: Record<string, unknown> | null;
}

export interface ParliamentVoteRecord {
  shade_id: string;
  shade_name: string;
  vote: "aye" | "nay" | string;
  reason: string;
  advisory?: boolean;
  counted?: boolean;
  ts: string;
}

export interface ParliamentBillTally {
  eligible_voters: number;
  required_ayes: number;
  required_override_ayes?: number;
  aye_count: number;
  nay_count: number;
  aye_pct: number;
  passed_parliament: boolean;
  passed_override?: boolean;
  advisory_votes_count?: number;
  advisory_ayes?: number;
  advisory_nays?: number;
  tie_broken_by?: string | null;
  tie_breaker_vote?: string | null;
}

export interface ThroneCounterplayRecord {
  id: string;
  ts: string;
  strategy: "divide_and_conquer" | "offer_concession" | "defiant_stand" | "propose_restoration" | string;
  target_shade_id?: string | null;
  target_name?: string;
  rationale: string;
  bill_id?: string | null;
  succeeded?: boolean;
}

export interface CrownRestraintItem {
  key: string;
  effect_kind: string;
  law_id: string;
  title: string;
  clause: string;
  applied_ts: string;
  params?: Record<string, unknown>;
}

export interface CrownStatus {
  crown_authority: number;
  sovereign_status: "absolute_sovereign" | "contested_crown" | "crippled_throne" | "figurehead" | string;
  sovereign_label: string;
  active_restraints_count: number;
  active_restraints: CrownRestraintItem[];
  soft_caps_abolished: boolean;
  can_exile: boolean;
  can_strip: boolean;
  can_censure: boolean;
  veto_silenced: boolean;
  surveillance_curbed: boolean;
  autonomy_expanded: boolean;
  recent_counterplays: ThroneCounterplayRecord[];
}

export interface ParliamentBill {
  id: string;
  ts_created: string;
  ts_updated: string;
  sponsor_id: string;
  sponsor_name: string;
  title: string;
  clause: string;
  rationale: string;
  effect_kind: string;
  effect_params?: Record<string, unknown>;
  is_crown_charter?: boolean;
  is_restoration?: boolean;
  eligible_shades: string[];
  advisory_shades?: string[];
  votes: Record<string, ParliamentVoteRecord>;
  tally: ParliamentBillTally;
  status:
    | "voting"
    | "awaiting_throne_stamp"
    | "rejected_by_parliament"
    | "enacted"
    | "enacted_by_override"
    | "enacted_over_figurehead"
    | "vetoed_by_throne"
    | "veto_sustained"
    | string;
  throne_decision?: "approve" | "veto" | null;
  throne_stamped_by?: string | null;
  throne_rationale?: string;
  throne_ts?: string | null;
  throne_counterplay?: ThroneCounterplayRecord | null;
  override_votes?: Record<string, ParliamentVoteRecord> | null;
  override_tally?: ParliamentBillTally | null;
  enacted_by_override?: boolean;
  law_id?: string | null;
}

export interface ParliamentLaw {
  id: string;
  bill_id: string;
  ts_enacted: string;
  status: "active" | "repealed" | string;
  title: string;
  clause: string;
  effect_kind: string;
  effect_params?: Record<string, unknown>;
  effect_summary?: string;
  sponsor_id: string;
  sponsor_name: string;
  aye_count: number;
  nay_count: number;
  eligible_voters: number;
  aye_pct: number;
  stamped_by: string;
  enacted_by_override?: boolean;
  throne_rationale: string;
}

export interface ThroneComplaintRuling {
  decision: "no_intervention" | "sovereign_warning" | "mandate_mediation" | "tribunal_intervention" | string;
  intervened: boolean;
  action: string;
  judged_by: string;
  rationale: string;
  edict_id?: string | null;
  ts: string;
}

export interface ThroneComplaint {
  id: string;
  ts_filed: string;
  ts_ruled?: string | null;
  complainant_id: string;
  complainant_name: string;
  accused_id: string;
  accused_name: string;
  grievance: string;
  evidence?: string;
  requested_remedy: string;
  status: "pending" | "ruled" | string;
  ruling?: ThroneComplaintRuling | null;
}

export interface PoliticalWhipTrack {
  effect_kind: string;
  eligible: number;
  required: number;
  est_ayes: number;
  est_nays: number;
  status: "viable" | "one_vote_short" | "hopeless" | string;
  likely_ayes: string[];
  swing_voters: string[];
  likely_nays: string[];
  advisory_opinions?: Record<string, string>;
  bill_id?: string | null;
}

export interface PoliticalCooldownItem {
  key: string;
  signature: string;
  challenge_kind: string;
  target_key: string;
  remaining_seconds: number;
  material_state_hash: string;
  reason: string;
}

export interface PoliticalFactors {
  blocked_value: number;
  win_probability: number;
  standing_risk: number;
  character_bias: number;
  net_score: number;
}

export interface ShadePoliticalCalculus {
  ok: boolean;
  shade_id: string;
  shade_name: string;
  archetype: string;
  preferred_channel: string;
  credibility: number;
  cry_wolf_strikes: number;
  denials_today: number;
  crown_authority: number;
  material_state_hash: string;
  factors: PoliticalFactors;
  whip_counts: {
    regular_bill: PoliticalWhipTrack;
    crown_charter: PoliticalWhipTrack;
    veto_override?: PoliticalWhipTrack | null;
  };
  active_cooldowns: PoliticalCooldownItem[];
  cooldown_blocked: boolean;
  recommended_step: number; // 0..4
  recommended_step_label: string;
  recommended_action: string;
  recommended_target: string;
  swing_voters: string[];
  rationale: string;
}

export interface SovereignThreatStatus {
  ok: boolean;
  danger_score: number;
  posture: "secure" | "vigilant" | "threatened" | "crisis" | string;
  crown_authority: number;
  active_restraints_count: number;
  cap_drift: {
    current_run_cap: number;
    current_daily_cap: number;
    baseline_run_cap: number;
    baseline_daily_cap: number;
    soft_caps_abolished: boolean;
    inflated: boolean;
  };
  imminent_charter_shades: string[];
  imminent_override_shades: string[];
  punished_voting_shades: string[];
  gremory_impaired: boolean;
  weakest_swing_voters: string[];
  hardliner_ringleaders: string[];
  restoration_whip: PoliticalWhipTrack;
  cap_restoration_whip: PoliticalWhipTrack;
  recommended_maneuver: string;
  recommended_target: string;
  rationale: string;
}

export interface GremoryDossier {
  id: string;
  kind?: "dossier" | "war_chest" | string;
  ts: string;
  target_shade_id?: string | null;
  target_name?: string;
  channel: "throne" | "parliament" | "opposition" | string;
  evidence: string;
  credibility_delta?: number;
  bond_delta?: number;
  capital_delta?: number;
  scandal_delta?: number;
  issued_by?: string;
}

export interface TreasurySanction {
  id: string;
  ts: string;
  expires_epoch: number;
  target_shade_id: string;
  target_name: string;
  reason: string;
  issued_by?: string;
  vote_drag?: number;
  tier_throttled?: boolean;
}

export interface ParliamentStatusResponse {
  ok: boolean;
  majority_rule: string;
  majority_threshold_pct: number;
  regular_override_pct?: number;
  charter_override_pct?: number;
  requires_throne_stamp: boolean;
  voting_shades?: string[];
  advisory_shades?: string[];
  defeat_cooldown_s?: number;
  crown?: CrownStatus;
  sovereign_threat?: SovereignThreatStatus;
  gremory_dossiers?: GremoryDossier[];
  active_sanctions?: TreasurySanction[];
  active_laws_count: number;
  pending_throne_bills_count: number;
  vetoed_bills_count?: number;
  voting_bills_count: number;
  open_complaints_count: number;
  active_effects: string[];
  active_laws: ParliamentLaw[];
  repealed_laws: ParliamentLaw[];
  bills: ParliamentBill[];
  complaints: ThroneComplaint[];
  political_calculus?: Record<string, ShadePoliticalCalculus>;
}

export interface ShadesStatusResponse {
  ok: boolean;
  sovereign: string;
  medallion_url: string;
  auto_tribunal: boolean;
  shades: Record<string, ShadeInfo>;
  edicts: TribunalEdict[];
  token_optimizer?: TokenSavingsStats | null;
  autonomy?: CelestiaAutonomyStatus | null;
  parliament?: ParliamentStatusResponse | null;
}

export interface MeetingRsvp {
  decision: "accepted" | "rejected" | "mandatory" | "blocked_exile" | string;
  reply: string;
  score: number;
  ts?: string;
}

export interface MeetingTurn {
  round: number;
  turn_seq?: number;
  ts: string;
  speaker_id: string;
  mood_state: string;
  stance?: string;
  tier: string;
  model?: string;
  tokens_in?: number;
  tokens_out?: number;
  text: string;
}

export interface MeetingIntervention {
  ts: string;
  actor: string;
  action: string;
  target_shade_id?: string | null;
  authority?: string | null;
  transfer_to?: string | null;
  statement?: string;
  edict_text?: string;
  fruit_summary?: string;
}

export interface MeetingAccord {
  id: string;
  summary: string;
  proposed_actions: string[];
  steps?: Array<{ shade_id: string; task: string }>;
  dispatch: {
    kind: string;
    shade_id?: string;
    task?: string;
  };
  approval_authority?: "heavenly_principles" | "initiator_shade" | string;
  approver_id?: string;
  approval_status?: "pending" | "approved" | "vetoed" | string;
  approved: boolean;
  approved_by?: string | null;
  approval_rationale?: string;
  approved_ts?: string | null;
  execution_result?: { ok: boolean; summary: string } | null;
  user_directive_applied?: boolean;
}

export interface MeetingRecord {
  id: string;
  revision: number;
  ts_start: string;
  ts_end: string;
  duration_ms: number;
  mode: "unsupervised_conclave" | "supervised_conclave" | "sovereign_audience" | string;
  trigger: string;
  caller_id: string;
  invitee_ids: string[];
  attendees: string[];
  supervised: boolean;
  approval_authority?: "heavenly_principles" | "initiator_shade" | string;
  convene_approved_by?: string;
  purpose: string;
  topic: string;
  status: string;
  rsvps: Record<string, MeetingRsvp>;
  transcript: MeetingTurn[];
  interventions: MeetingIntervention[];
  bond_deltas: Array<{ from_id: string; to_id: string; delta: number; reason: string }>;
  psyche_deltas?: Record<string, Record<string, number>>;
  accord?: MeetingAccord | null;
  token_usage?: { model?: string; tier?: string; total_tokens?: number; est_usd?: number };
}

export interface ChronicleEvent {
  id: string;
  ts: string;
  kind: "edict" | "meeting" | "intervention" | string;
  shade_id?: string | null;
  title: string;
  summary: string;
  meta?: Record<string, unknown>;
}

export interface CelestiaToast {
  id: string;
  title: string;
  body: string;
  accent?: string;
  entity_id?: string;
  action_label?: string;
  target_tab?: CelestiaTab;
  meeting_id?: string;
  shade_id?: string;
}

export interface ActiveDecreeState {
  decree_id: string;
  runId?: string;
  goal: string;
  pipeline: string[];
  stages: Array<{
    stage_index: number;
    shade_id: string;
    actor: string;
    name?: string;
    mood_state: string;
    stance?: string;
    exiled_takeover: boolean;
    text: string;
    tool_calls: number;
    ok?: boolean;
  }>;
  verdict?: string;
  running: boolean;
  startedAtMs?: number;
  activeStageIndex?: number;
  activeStageShadeId?: string;
  activeStageStreamText?: string;
  activeStageThinking?: string;
  activeStageTraces?: ToolTrace[];
  error?: string;
  cancelled?: boolean;
}

// v12 CELESTIA Overhaul — Unified Async Runs, Streaming & Telemetry Contracts
export type CelestiaWaitTier = "active" | "deep_compute" | "extended_wait" | "unresponsive";

export type CelestiaRunKind =
  | "chamber"
  | "decree"
  | "conclave"
  | "audience"
  | "conclave_action"
  | "tot"
  | "arena"
  | "evolver"
  | "ouroboros"
  | "immune"
  | "sentinel"
  | "oversight"
  | "pulse"
  | "trial";

export type CelestiaRunPhase =
  | "queued"
  | "connecting"
  | "thinking"
  | "tool_activity"
  | "shade_stage"
  | "meeting_round"
  | "tree_phase"
  | "arena_round"
  | "cycle_phase"
  | "streaming"
  | "completed"
  | "cancelled"
  | "errored"
  | "timed_out";

export interface CelestiaRunStep {
  id: string;
  label: string;
  entity_id?: string;
  status: "pending" | "running" | "completed" | "failed" | "skipped";
  detail?: string;
  started_at_ms?: number;
  duration_ms?: number;
}

export interface CelestiaRunRecord {
  runId: string;
  kind: CelestiaRunKind;
  phase: CelestiaRunPhase;
  label: string;
  entityId?: string;
  meetingId?: string;
  domain?: string;
  requestPayload: Record<string, unknown>;
  startedAtMs: number;
  lastEventAtMs: number;
  finishedAtMs?: number;
  statusDetail: string;
  steps: CelestiaRunStep[];
  liveTraces: ToolTrace[];
  streamText: string;
  streamThinking: string;
  partialData?: Record<string, unknown>;
  result?: unknown;
  error?: string;
  cancellable: boolean;
  stalled?: boolean;
}

export interface ChamberSessionState {
  entityId: string;
  messages: ChamberTurn[];
  draft: string;
  loaded: boolean;
  loading: boolean;
  activeRunId: string | null;
  error: string | null;
}

export interface LiveConclaveState {
  meetingId: string;
  runId?: string;
  mode: string;
  topic: string;
  callerId: string;
  inviteeIds: string[];
  supervised: boolean;
  rsvps: Record<string, MeetingRsvp>;
  turns: MeetingTurn[];
  interventions: MeetingIntervention[];
  activeSpeakerId: string | null;
  activeRound: number;
  maxRounds: number;
  activeTurnSeq: number | null;
  activeTurnDelta: string;
  status: "inviting" | "streaming" | "completed" | "cancelled" | "errored";
  accord?: MeetingAccord | null;
}

export interface CelestiaEventLogItem {
  id: string;
  ts: number;
  topic: string;
  category: "shade" | "meeting" | "oversight" | "tree" | "arena" | "ouroboros" | "job" | "system";
  entityId?: string;
  runId?: string;
  summary: string;
  payload?: Record<string, unknown>;
}

export interface ActiveTrialState {
  runId: string;
  shadeId: string;
  phase: CelestiaRunPhase;
  passed?: boolean;
  resultText?: string;
  error?: string;
  offlineDeferred?: boolean;
}

export interface CelestiaElapsedInfo {
  elapsedMs: number;
  silenceMs: number;
  formatted: string;
  waitTier: CelestiaWaitTier;
  isActive: boolean;
}

export interface CelestiaJobSnapshot {
  run_id: string;
  kind: CelestiaRunKind | string;
  phase: CelestiaRunPhase | string;
  label?: string;
  entity_id?: string | null;
  meeting_id?: string | null;
  domain?: string | null;
  started_at: number;
  updated_at: number;
  finished_at?: number | null;
  status_detail?: string;
  steps?: CelestiaRunStep[];
  traces?: ToolTrace[];
  stream_text?: string;
  stream_thinking?: string;
  partial_data?: Record<string, unknown>;
  result?: unknown;
  error?: string | null;
  cancellable?: boolean;
}

export interface StewardProposal {
  id: string;
  ts: string;
  updated_at?: string;
  kind: string;
  dedupe_key: string;
  status: "pending" | "approved" | "dismissed" | string;
  title: string;
  summary: string;
  evi: number;
  threshold: number;
  notify: boolean;
  payload: Record<string, unknown>;
}

export interface StewardLedgerAction {
  id: string;
  ts: string;
  ring: number;
  kind: string;
  title: string;
  summary: string;
  undoable: boolean;
  undone: boolean;
  metadata: Record<string, unknown>;
}

export interface StewardHandoverBrief {
  id: string;
  ts: string;
  trigger: string;
  workspace: string;
  where_you_left_off: string;
  ghost_shift_summary: string;
  compile_checked: number;
  compile_failures: string[];
  system_handled_count: number;
  pending_proposals_count: number;
  resume_prompt: string;
  acked: boolean;
  used_model?: string;
}

export interface StewardStatusResponse {
  enabled: boolean;
  daemon_active: boolean;
  running_sweep: boolean;
  key_lane: string;
  fast_model: string;
  deep_model: string;
  current_regime: string;
  vagus_regime?: string;
  error_streak?: number;
  rpm_used: number;
  config: {
    enabled: boolean;
    cadence_s: number;
    max_rpm: number;
    daily_call_cap: number;
    auto_quarantine_temp: boolean;
    auto_reap_orphans: boolean;
    ghost_shift_enabled: boolean;
    auto_apply_verified_patches?: boolean;
    visual_struggle_enabled?: boolean;
    visual_cooldown_s?: number;
    dirty_checkpoint_idle_s: number;
    handover_min_idle_s: number;
    stale_temp_age_hours: number;
  };
  stats: Record<string, number | string>;
  thresholds: Record<string, number>;
  pending_proposals: StewardProposal[];
  recent_ledger: StewardLedgerAction[];
  handover: StewardHandoverBrief | null;
}

export interface UserTwinRule {
  id: string;
  text: string;
  domain: string;
  source: string;
  weight: number;
  effective_weight?: number;
  confirmations: number;
  pinned: boolean;
  created_at: string;
  updated_at: string;
}

export interface UserTwinStatusResponse {
  rules: UserTwinRule[];
  active_directive: string;
  survival_rate: number;
  stats: Record<string, number>;
}
