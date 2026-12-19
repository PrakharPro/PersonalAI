import { create } from "zustand";
import { api } from "./api";
import type {
  ApprovalCard,
  AutomationItem,
  ChatMessage,
  CompanionRuntimeState,
  InspectorTab,
  McpPreset,
  McpServerInfo,
  NavSection,
  ProviderCatalogEntry,
  SkillItem,
  SubagentInfo,
  ThemeId,
  ThreadArtifact,
  ThreadSummary,
  ToolTrace,
  TrustMode,
} from "./types";

interface WorkbenchStore {
  ready: boolean;
  wsConnected: boolean;
  wsUrl: string;
  theme: ThemeId;
  nav: NavSection;
  railCollapsed: boolean;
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
  messages: ChatMessage[];
  artifacts: ThreadArtifact[];
  activeArtifact: ThreadArtifact | null;
  liveTraces: ToolTrace[];
  pendingApproval: ApprovalCard | null;

  streamingId: string | null;
  streamingText: string;
  statusText: string;
  voiceState: { state: string; level: number; live_mode: boolean };

  subagents: SubagentInfo[];
  projectRuns: Array<Record<string, unknown>>;
  shellJobs: Array<Record<string, unknown>>;
  automations: AutomationItem[];
  skills: SkillItem[];
  mcpServers: McpServerInfo[];
  mcpPresets: McpPreset[];

  bootstrap: () => Promise<void>;
  setWsConnected: (connected: boolean) => void;
  setTheme: (theme: ThemeId) => void;
  setNav: (nav: NavSection) => void;
  toggleRail: () => void;
  setInspector: (open: boolean, tab?: InspectorTab) => void;
  openArtifact: (art: ThreadArtifact) => void;
  toggleSubvocal: () => void;
  setModelSelection: (provider: string, model: string) => void;
  setEffortSelection: (effort: string) => void;

  selectThread: (threadId: string) => Promise<void>;
  createThread: (title?: string, workspacePath?: string) => Promise<void>;
  deleteThread: (threadId: string) => Promise<void>;
  setTrustMode: (mode: TrustMode) => Promise<void>;
  setDndMode: (enabled: boolean) => Promise<void>;
  setOverlayCompact: (compact: boolean) => Promise<void>;
  sendMessage: (payload: {
    text: string;
    include_vision?: boolean;
    attachments?: Array<{ kind: string; name?: string; path?: string; data_url?: string }>;
    context_refs?: string[];
  }) => Promise<void>;
  respondApproval: (decision: "approve" | "deny") => Promise<void>;
  refreshRuns: () => Promise<void>;
  refreshAutomationsAndSkills: () => Promise<void>;
  refreshMcp: () => Promise<void>;
  handleWsMessage: (msg: Record<string, unknown>) => void;
}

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

export const useWorkbenchStore = create<WorkbenchStore>((set, get) => ({
  ready: false,
  wsConnected: false,
  wsUrl: "ws://127.0.0.1:8765",
  theme: (localStorage.getItem("kiri_theme") as ThemeId) || "obsidian",
  nav: "chat",
  railCollapsed: false,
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
  messages: [],
  artifacts: [],
  activeArtifact: null,
  liveTraces: [],
  pendingApproval: null,

  streamingId: null,
  streamingText: "",
  statusText: "",
  voiceState: { state: "idle", level: 0, live_mode: false },

  subagents: [],
  projectRuns: [],
  shellJobs: [],
  automations: [],
  skills: [],
  mcpServers: [],
  mcpPresets: [],

  bootstrap: async () => {
    try {
      const data = await api.bootstrap();
      const theme = (localStorage.getItem("kiri_theme") as ThemeId) || (data.theme as ThemeId) || "obsidian";
      document.documentElement.setAttribute("data-theme", theme);
      const st = (data.state || DEFAULT_RUNTIME) as CompanionRuntimeState;
      set({
        ready: true,
        wsUrl: String(data.ws_url || "ws://127.0.0.1:8765"),
        theme,
        runtime: { ...DEFAULT_RUNTIME, ...st },
        voiceState: (data.voice_state as { state: string; level: number; live_mode: boolean }) || {
          state: "idle",
          level: 0,
          live_mode: false,
        },
        personaSettings: (data.persona_settings as Record<string, unknown>) || {},
        models: (data.models as ProviderCatalogEntry[]) || [],
        threads: (data.threads as ThreadSummary[]) || [],
        messages: (data.messages as ChatMessage[]) || [],
        artifacts: (data.artifacts as ThreadArtifact[]) || [],
        subagents: (data.subagents as SubagentInfo[]) || [],
        automations: (data.automations as AutomationItem[]) || [],
        skills: (data.skills as SkillItem[]) || [],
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

  setNav: (nav) => set({ nav }),
  toggleRail: () => set((s) => ({ railCollapsed: !s.railCollapsed })),
  setInspector: (open, tab) => set((s) => ({ inspectorOpen: open, inspectorTab: tab || s.inspectorTab })),
  openArtifact: (art) => set({ activeArtifact: art, inspectorOpen: true, inspectorTab: "artifacts" }),
  toggleSubvocal: () => set((s) => ({ showSubvocal: !s.showSubvocal })),
  setModelSelection: (provider, model) => set({ selectedProvider: provider, selectedModel: model }),
  setEffortSelection: (effort) => set({ selectedEffort: effort }),

  selectThread: async (threadId) => {
    const [mRes, aRes] = await Promise.all([api.threadMessages(threadId), api.threadArtifacts(threadId)]);
    const target = get().threads.find((t) => t.id === threadId);
    set((s) => ({
      runtime: {
        ...s.runtime,
        active_thread_id: threadId,
        active_workspace_path: target?.workspace_path || s.runtime.active_workspace_path,
      },
      messages: (mRes.messages as ChatMessage[]) || [],
      artifacts: (aRes.artifacts as ThreadArtifact[]) || [],
      streamingId: null,
      streamingText: "",
      liveTraces: [],
      nav: "chat",
    }));
  },

  createThread: async (title = "New Chat", workspacePath = "") => {
    const res = await api.createThread({
      title,
      workspace_path: workspacePath || get().runtime.active_workspace_path,
      trust_mode: get().runtime.trust_mode,
    });
    const listRes = await api.listThreads();
    set((s) => ({
      threads: listRes.threads || s.threads,
      runtime: { ...s.runtime, active_thread_id: res.thread.id },
      messages: [],
      artifacts: [],
      liveTraces: [],
      nav: "chat",
    }));
  },

  deleteThread: async (threadId) => {
    await api.deleteThread(threadId);
    const listRes = await api.listThreads();
    set({ threads: listRes.threads || [] });
    if (get().runtime.active_thread_id === threadId) {
      await get().selectThread("default");
    }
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
    const userMsg: ChatMessage = {
      id: `local_${Date.now()}`,
      thread_id: tid,
      role: "user",
      content: text || `[Attached ${attachments.length} item(s)]`,
      attachments,
      created_at: new Date().toISOString(),
    };
    set((prev) => ({
      messages: [...prev.messages, userMsg],
      liveTraces: [],
      statusText: "Thinking...",
    }));
    await api.sendChat({
      text,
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
  },

  respondApproval: async (decision) => {
    const card = get().pendingApproval;
    if (!card) return;
    await api.sendApproval(card.approval_id, decision);
    set({ pendingApproval: null });
  },

  refreshRuns: async () => {
    const res = await api.getRuns();
    set({
      subagents: (res.subagents as SubagentInfo[]) || [],
      projectRuns: (res.project_runs as Array<Record<string, unknown>>) || [],
      shellJobs: (res.shell_jobs as Array<Record<string, unknown>>) || [],
    });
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
    if (t === "set_pose" && msg.pose) {
      set((s) => ({ runtime: { ...s.runtime, mood: String(msg.pose) } }));
    } else if (t === "set_trust_mode" && msg.trust_mode) {
      set((s) => ({ runtime: { ...s.runtime, trust_mode: msg.trust_mode as TrustMode } }));
    } else if (t === "set_dnd_mode") {
      set((s) => ({ runtime: { ...s.runtime, dnd_mode: Boolean(msg.enabled) } }));
    } else if (t === "set_overlay_compact") {
      set((s) => ({ runtime: { ...s.runtime, compact_overlay_mode: Boolean(msg.compact) } }));
    } else if (t === "chat_status") {
      set({ statusText: msg.status === "idle" ? "" : String(msg.detail || "Thinking...") });
    } else if (t === "chat_stream_start") {
      set({ streamingId: String(msg.stream_id || "stream"), streamingText: "", statusText: "" });
    } else if (t === "chat_stream_delta") {
      set((s) => ({ streamingText: s.streamingText + String(msg.delta || "") }));
    } else if (t === "chat_stream_end") {
      const finalText = String(msg.text || get().streamingText || "");
      const traces = get().liveTraces;
      set((s) => ({
        streamingId: null,
        streamingText: "",
        statusText: "",
        liveTraces: [],
        messages: finalText
          ? [
              ...s.messages,
              {
                id: `asst_${Date.now()}`,
                thread_id: String(msg.thread_id || s.runtime.active_thread_id),
                role: "assistant",
                content: finalText,
                mood: String(msg.mood || s.runtime.mood),
                provider: String(msg.provider || ""),
                model: String(msg.model || ""),
                subvocal: String(msg.subvocal || ""),
                tool_traces: traces,
                created_at: new Date().toISOString(),
              },
            ]
          : s.messages,
      }));
    } else if (t === "chat_message") {
      const role = String(msg.role || "assistant");
      const content = String(msg.text || msg.content || "");
      if (!content) return;
      const prevMsgs = get().messages;
      const last = prevMsgs[prevMsgs.length - 1];
      // Avoid duplicate if already added locally or by chat_stream_end
      if (last && last.role === role && last.content === content) return;
      if (role === "assistant") {
        set((s) => ({
          statusText: "",
          messages: [
            ...s.messages,
            {
              id: msg.id ? String(msg.id) : `msg_${Date.now()}`,
              role: "assistant",
              content,
              mood: String(msg.mood || msg.pose || s.runtime.mood),
              provider: String(msg.provider || ""),
              model: String(msg.model || ""),
              tool_traces: s.liveTraces,
              created_at: new Date().toISOString(),
            },
          ],
          liveTraces: [],
        }));
      }
    } else if (t === "tool_trace") {
      const trace: ToolTrace = {
        trace_id: String(msg.trace_id || ""),
        tool_name: String(msg.tool_name || ""),
        status: String(msg.status || "running"),
        args_preview: String(msg.args_preview || ""),
        summary: String(msg.summary || ""),
        output_preview: String(msg.output_preview || ""),
        duration_ms: Number(msg.duration_ms || 0),
      };
      set((s) => {
        const idx = s.liveTraces.findIndex((x) => x.trace_id && x.trace_id === trace.trace_id);
        const next = [...s.liveTraces];
        if (idx >= 0) next[idx] = trace;
        else next.push(trace);
        return { liveTraces: next };
      });
    } else if (t === "approval_request") {
      set({
        pendingApproval: {
          approval_id: String(msg.approval_id || ""),
          tool_name: String(msg.tool_name || ""),
          arguments_preview: String(msg.arguments_preview || ""),
          risk: String(msg.risk || "high"),
          expires_at: Number(msg.expires_at || 0),
        },
      });
    } else if (t === "approval_resolved") {
      set({ pendingApproval: null });
    } else if (t === "chat_artifact" && msg.artifact) {
      const art = msg.artifact as ThreadArtifact;
      set((s) => ({
        artifacts: [art, ...s.artifacts],
        activeArtifact: art,
        inspectorOpen: true,
        inspectorTab: "artifacts",
      }));
    } else if (t === "subagent_update" && msg.subagent) {
      const sub = msg.subagent as SubagentInfo;
      set((s) => {
        const others = s.subagents.filter((x) => x.id !== sub.id);
        return { subagents: [sub, ...others], inspectorOpen: true, inspectorTab: "runs" };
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
