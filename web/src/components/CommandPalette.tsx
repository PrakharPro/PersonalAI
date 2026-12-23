import { useEffect, useMemo, useRef, useState } from "react";
import {
  AudioWaveform,
  BarChart3,
  BellOff,
  Brain,
  Clock,
  Columns2,
  Cpu,
  Crown,
  Database,
  Dna,
  Eye,
  FolderGit2,
  GitBranch,
  Globe,
  Hammer,
  HeartPulse,
  History,
  Home,
  Infinity as InfinityIcon,
  LayoutGrid,
  ListChecks,
  MessageSquare,
  Network,
  Orbit,
  Palette,
  PanelBottom,
  PanelLeft,
  PanelRight,
  Plus,
  RotateCcw,
  Scale,
  Search,
  Settings,
  Shield,
  SlidersHorizontal,
  Smartphone,
  Sparkles,
  Swords,
  Terminal,
  Users,
  Workflow,
  Zap,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { ThemeId, ThreadSearchHit, TrustMode } from "../types";
import { useCelestiaLayoutStore } from "./celestia/celestiaLayoutStore";

interface PaletteItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  icon: typeof MessageSquare;
  onSelect: () => void;
}

export function CommandPalette() {
  const open = useWorkbenchStore((s) => s.commandPaletteOpen);
  const setOpen = useWorkbenchStore((s) => s.setCommandPaletteOpen);
  const threads = useWorkbenchStore((s) => s.threads);
  const models = useWorkbenchStore((s) => s.models);
  const automations = useWorkbenchStore((s) => s.automations);
  const runtime = useWorkbenchStore((s) => s.runtime);
  const selectThread = useWorkbenchStore((s) => s.selectThread);
  const createThread = useWorkbenchStore((s) => s.createThread);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const setTheme = useWorkbenchStore((s) => s.setTheme);
  const setTrustMode = useWorkbenchStore((s) => s.setTrustMode);
  const setDndMode = useWorkbenchStore((s) => s.setDndMode);
  const setModelSelection = useWorkbenchStore((s) => s.setModelSelection);
  const setCanvasOpen = useWorkbenchStore((s) => s.setCanvasOpen);
  const canvasOpen = useWorkbenchStore((s) => s.canvasOpen);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const setThreadWorkspace = useWorkbenchStore((s) => s.setThreadWorkspace);
  const toggleTerminal = useWorkbenchStore((s) => s.toggleTerminal);
  const terminalOpen = useWorkbenchStore((s) => s.terminalOpen);
  const setVoiceOrbOpen = useWorkbenchStore((s) => s.setVoiceOrbOpen);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const setCapabilitiesTab = useWorkbenchStore((s) => s.setCapabilitiesTab);
  const councilMode = useWorkbenchStore((s) => s.councilMode);
  const setCouncilMode = useWorkbenchStore((s) => s.setCouncilMode);
  const celestiaMode = useWorkbenchStore((s) => s.celestiaMode);
  const setCelestiaMode = useWorkbenchStore((s) => s.setCelestiaMode);
  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const refreshCheckpoints = useWorkbenchStore((s) => s.refreshCheckpoints);

  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState(0);
  const [msgHits, setMsgHits] = useState<ThreadSearchHit[]>([]);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIdx(0);
    setMsgHits([]);
    window.setTimeout(() => inputRef.current?.focus(), 10);
  }, [open]);

  // Debounced cross-thread message search
  useEffect(() => {
    if (!open) return;
    const q = query.trim();
    if (q.length < 2) {
      setMsgHits([]);
      return;
    }
    const timer = window.setTimeout(() => {
      void api
        .searchThreads(q)
        .then((res) => setMsgHits(res.results || []))
        .catch(() => setMsgHits([]));
    }, 180);
    return () => window.clearTimeout(timer);
  }, [open, query]);

  const items = useMemo<PaletteItem[]>(() => {
    const close = () => setOpen(false);
    const list: PaletteItem[] = [
      {
        id: "act:new-thread",
        group: "Actions",
        label: "New Chat Thread",
        hint: "Ctrl+N",
        icon: Plus,
        onSelect: () => {
          close();
          void createThread("New Chat");
        },
      },
      {
        id: "act:toggle-canvas",
        group: "Actions",
        label: canvasOpen ? "Hide Live Canvas" : "Open Live Canvas",
        hint: "Ctrl+\\",
        icon: Sparkles,
        onSelect: () => {
          close();
          setCanvasOpen(!canvasOpen);
        },
      },
      {
        id: "act:toggle-terminal",
        group: "Actions",
        label: terminalOpen ? "Hide Interactive Terminal" : "Toggle Interactive Terminal",
        hint: "Ctrl+J",
        icon: Terminal,
        onSelect: () => {
          close();
          toggleTerminal();
        },
      },
      {
        id: "act:voice-orb",
        group: "Actions",
        label: "Open Voice Orb HUD",
        hint: "Ctrl+Shift+V",
        icon: AudioWaveform,
        onSelect: () => {
          close();
          setVoiceOrbOpen(true);
        },
      },
      {
        id: "act:launch-team",
        group: "Actions",
        label: "Launch Multi-Agent Team",
        icon: Users,
        onSelect: () => {
          close();
          setNav("runs");
        },
      },
      {
        id: "act:deep-research",
        group: "Actions",
        label: "Run Deep Research",
        icon: Globe,
        onSelect: () => {
          close();
          injectComposerPrompt("Run deep research on: ");
        },
      },
      {
        id: "act:index-rag",
        group: "Actions",
        label: "Index Workspace RAG",
        icon: Database,
        onSelect: () => {
          close();
          void api.knowledgeIndex({ workspace: runtime.active_workspace_path || undefined }).catch(() => {});
          setNav("memory");
        },
      },
      {
        id: "act:command-center",
        group: "Actions",
        label: "Open Command Center (APEX Cockpit)",
        hint: "Ctrl+0",
        icon: Home,
        onSelect: () => {
          close();
          setNav("command");
        },
      },
      {
        id: "act:create-checkpoint",
        group: "Actions",
        label: "Create Workspace Checkpoint",
        icon: History,
        onSelect: () => {
          close();
          void api
            .createCheckpoint({ workspace: runtime.active_workspace_path || undefined, label: "Palette snapshot" })
            .then(() => refreshCheckpoints())
            .catch(() => {});
        },
      },
      {
        id: "act:launch-mission",
        group: "Actions",
        label: "Launch Autonomous Mission",
        icon: Orbit,
        onSelect: () => {
          close();
          setNav("runs");
        },
      },
      {
        id: "act:open-forge",
        group: "Actions",
        label: "Open Tool Forge (Live Python Tools)",
        icon: Hammer,
        onSelect: () => {
          close();
          setCapabilitiesTab("forge");
          setNav("capabilities");
        },
      },
      {
        id: "act:open-graph",
        group: "Actions",
        label: "Open Knowledge Graph & Learned Fixes",
        icon: Network,
        onSelect: () => {
          close();
          setNav("memory");
        },
      },
      {
        id: "act:app-studio",
        group: "Actions",
        label: "Open App Studio (Live Mini-Apps)",
        icon: LayoutGrid,
        onSelect: () => {
          close();
          setCapabilitiesTab("apps");
          setNav("capabilities");
        },
      },
      {
        id: "act:photographic-recall",
        group: "Actions",
        label: "Open Photographic Recall & Clipboard Vault",
        icon: Clock,
        onSelect: () => {
          close();
          setNav("memory");
        },
      },
      {
        id: "act:goal-planner",
        group: "Actions",
        label: "Open Hierarchical Goal Planner",
        icon: ListChecks,
        onSelect: () => {
          close();
          setNav("runs");
        },
      },
      {
        id: "act:cost-analytics",
        group: "Actions",
        label: "Open Cost & Speed Routing Analytics",
        icon: BarChart3,
        onSelect: () => {
          close();
          setNav("runs");
        },
      },
      {
        id: "act:remote-mobile",
        group: "Actions",
        label: "Open Phone / Remote Bridge (QR & Telegram)",
        icon: Smartphone,
        onSelect: () => {
          close();
          openSettingsModal("remote");
        },
      },
      {
        id: "act:ouroboros-vitality",
        group: "Actions",
        label: "Open Ouroboros Vitality Cockpit",
        icon: InfinityIcon,
        onSelect: () => {
          close();
          setCelestiaTab("ouroboros");
          setNav("celestia");
        },
      },
      {
        id: "act:ouroboros-cycle",
        group: "Actions",
        label: "Run Ouroboros Metabolism Cycle",
        icon: Sparkles,
        onSelect: () => {
          close();
          void api.ouroborosRunCycle({ trigger: "manual" }).catch(() => {});
          setCelestiaTab("ouroboros");
          setNav("celestia");
        },
      },
      {
        id: "act:immune-heal",
        group: "Actions",
        label: "Run Immune Auto-Heal",
        icon: HeartPulse,
        onSelect: () => {
          close();
          void api.immuneHealNow().catch(() => {});
          setCelestiaTab("ouroboros");
          setNav("celestia");
        },
      },
      {
        id: "act:sentinel-run",
        group: "Actions",
        label: "Run Capability Sentinel Benchmark",
        icon: Shield,
        onSelect: () => {
          close();
          void api.sentinelRun().catch(() => {});
          setCelestiaTab("ouroboros");
          setNav("celestia");
        },
      },
      {
        id: "act:celestia-cockpit",
        group: "Actions",
        label: "Open Celestia Neural Cockpit (Tree of Thought)",
        hint: "Ctrl+5",
        icon: Crown,
        onSelect: () => {
          close();
          setCelestiaTab("tot");
          setNav("celestia");
        },
      },
      {
        id: "act:celestia-mode",
        group: "Actions",
        label: celestiaMode ? "Disable Celestia Reasoner Mode" : "Toggle Celestia Tree-of-Thought Mode",
        icon: Sparkles,
        onSelect: () => {
          close();
          setCelestiaMode(!celestiaMode);
          setNav("chat");
        },
      },
      {
        id: "act:celestia-foresight",
        group: "Actions",
        label: "Open Celestia Neural Foresight",
        icon: Eye,
        onSelect: () => {
          close();
          setCelestiaTab("foresight");
          setNav("celestia");
        },
      },
      {
        id: "act:celestia-evolver",
        group: "Actions",
        label: "Open Celestia Prompt Evolution Lab",
        icon: Dna,
        onSelect: () => {
          close();
          setCelestiaTab("evolver");
          setNav("celestia");
        },
      },
      {
        id: "act:celestia-arena",
        group: "Actions",
        label: "Open Celestia Red/Blue Verification Arena",
        icon: Swords,
        onSelect: () => {
          close();
          setCelestiaTab("arena");
          setNav("celestia");
        },
      },
      {
        id: "act:toggle-council",
        group: "Actions",
        label: councilMode ? "Disable Council Mode" : "Toggle Council Mode (3-Seat Deliberation)",
        icon: Scale,
        onSelect: () => {
          close();
          setCouncilMode(!councilMode);
          setNav("chat");
        },
      },
      {
        id: "act:settings",
        group: "Actions",
        label: "Open Settings & Studio",
        hint: "Ctrl+,",
        icon: Settings,
        onSelect: () => {
          close();
          openSettingsModal("general");
        },
      },
      {
        id: "act:dnd",
        group: "Actions",
        label: runtime.dnd_mode ? "Disable Do Not Disturb" : "Enable Do Not Disturb",
        icon: BellOff,
        onSelect: () => {
          close();
          void setDndMode(!runtime.dnd_mode);
        },
      },
      {
        id: "act:git-push",
        group: "Actions",
        label: "Git Commit & Push Workspace",
        icon: GitBranch,
        onSelect: () => {
          close();
          void api.gitPush({ workspace: runtime.active_workspace_path || undefined });
        },
      },
      {
        id: "nav:chat",
        group: "Navigation",
        label: "Go to Chat",
        hint: "Ctrl+1",
        icon: MessageSquare,
        onSelect: () => {
          close();
          setNav("chat");
        },
      },
      {
        id: "nav:runs",
        group: "Navigation",
        label: "Go to Runs & Execution Console",
        hint: "Ctrl+2",
        icon: Cpu,
        onSelect: () => {
          close();
          setNav("runs");
        },
      },
      {
        id: "nav:capabilities",
        group: "Navigation",
        label: "Go to Capabilities (Skills, MCP, Automations)",
        hint: "Ctrl+3",
        icon: Workflow,
        onSelect: () => {
          close();
          setNav("capabilities");
        },
      },
      {
        id: "nav:memory",
        group: "Navigation",
        label: "Go to Memory & Context Vault",
        hint: "Ctrl+4",
        icon: Brain,
        onSelect: () => {
          close();
          setNav("memory");
        },
      },
    ];

    // Trust Modes
    for (const tm of [
      { id: "plan" as TrustMode, label: "Trust Mode: Plan (Read-Only)" },
      { id: "supervised" as TrustMode, label: "Trust Mode: Supervised" },
      { id: "full_auto" as TrustMode, label: "Trust Mode: Full Auto" },
    ]) {
      list.push({
        id: `trust:${tm.id}`,
        group: "Mode",
        label: tm.label,
        hint: runtime.trust_mode === tm.id ? "Active" : "Shift+Tab",
        icon: Shield,
        onSelect: () => {
          close();
          void setTrustMode(tm.id);
        },
      });
    }

    // Themes
    for (const th of [
      { id: "obsidian" as ThemeId, label: "Theme: Obsidian (Dark)" },
      { id: "midnight" as ThemeId, label: "Theme: Midnight (Slate Blue)" },
      { id: "daylight" as ThemeId, label: "Theme: Daylight (Light)" },
    ]) {
      list.push({
        id: `theme:${th.id}`,
        group: "Theme",
        label: th.label,
        icon: Palette,
        onSelect: () => {
          close();
          setTheme(th.id);
        },
      });
    }

    // Models
    list.push({
      id: "model:auto",
      group: "Models",
      label: "Switch Model: Auto Router",
      icon: Zap,
      onSelect: () => {
        close();
        setModelSelection("", "");
      },
    });
    for (const p of models.filter((m) => m.configured)) {
      const opts = p.model_options?.length
        ? p.model_options
        : p.models.map((m) => ({ id: m, label: m }));
      for (const m of opts) {
        list.push({
          id: `model:${p.id}:${m.id}`,
          group: "Models",
          label: `Model: ${m.label}`,
          hint: p.label,
          icon: Zap,
          onSelect: () => {
            close();
            setModelSelection(p.id, m.id);
          },
        });
      }
    }

    // v11 Heavenly Principles & Five Shades Commands
    list.push(
      {
        id: "v11:throne",
        group: "Celestia & Shades",
        label: "Open Throne of Celestia & Six Shades",
        hint: "/throne",
        icon: Crown,
        onSelect: () => {
          close();
          openCelestiaTab("throne");
        },
      },
      {
        id: "v12:gremory",
        group: "Celestia & Shades",
        label: "Consult Gremory — Shade of Economy",
        hint: "@gremory",
        icon: Scale,
        onSelect: () => {
          close();
          setNav("chat");
          injectComposerPrompt("@gremory Audit current per-Shade soft-cap token usage and advisories.");
        },
      },
      {
        id: "v11:conclaves",
        group: "Celestia & Shades",
        label: "Open Conclave & Meeting Logs",
        hint: "/conclave",
        icon: MessageSquare,
        onSelect: () => {
          close();
          openCelestiaTab("conclaves");
        },
      },
      {
        id: "v11:call_conclave",
        group: "Celestia & Shades",
        label: "Call Inter-Shade Conclave",
        hint: "Logos • Asmoday • Istaroth",
        icon: Users,
        onSelect: () => {
          close();
          void api.callShadeMeeting({ caller_id: "reason", invitee_ids: ["space", "time"], topic: "Review active workspace invariants" }).catch(() => {});
          openCelestiaTab("conclaves");
        },
      },
      {
        id: "v11:audience",
        group: "Celestia & Shades",
        label: "Convene Heavenly Principles Audience",
        hint: "Mandatory summons",
        icon: Scale,
        onSelect: () => {
          close();
          void api.conveneSovereignAudience({ target_shade_ids: ["reason", "death"], purpose: "counsel", agenda: "Readiness review before the Throne" }).catch(() => {});
          openCelestiaTab("conclaves");
        },
      },
      {
        id: "v11:decree",
        group: "Celestia & Shades",
        label: "Issue 5-Shade Sovereign Decree",
        hint: "/decree",
        icon: Sparkles,
        onSelect: () => {
          close();
          setNav("chat");
          injectComposerPrompt("/decree ");
        },
      },
      {
        id: "v11:token_saver",
        group: "Celestia & Shades",
        label: "Toggle Cheapest-Model Token Saver",
        hint: "nano/lite routing",
        icon: Zap,
        onSelect: () => {
          close();
          void api.tokenSavingsStatus().then((r) => api.updateTokenSavings({ enabled: !r.stats.enabled })).catch(() => {});
        },
      },
      // Celestia Workspace Layout & Quick Controls
      {
        id: "cel-layout:focus",
        group: "Celestia Workspace",
        label: "Celestia Layout: Focus Mode",
        hint: "Alt+1",
        icon: LayoutGrid,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().applyPreset("focus");
        },
      },
      {
        id: "cel-layout:command",
        group: "Celestia Workspace",
        label: "Celestia Layout: Command Split",
        hint: "Alt+2",
        icon: Columns2,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().applyPreset("command");
        },
      },
      {
        id: "cel-layout:telemetry",
        group: "Celestia Workspace",
        label: "Celestia Layout: Telemetry Deck",
        hint: "Alt+3",
        icon: SlidersHorizontal,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().applyPreset("telemetry");
        },
      },
      {
        id: "cel-layout:reset",
        group: "Celestia Workspace",
        label: "Celestia: Reset Workspace Layout",
        hint: "Alt+0",
        icon: RotateCcw,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().resetLayout();
        },
      },
      {
        id: "cel-layout:left-dock",
        group: "Celestia Workspace",
        label: "Celestia: Cycle Left Pantheon Dock",
        hint: "Alt+[",
        icon: PanelLeft,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().cycleLeftDock();
        },
      },
      {
        id: "cel-layout:right-inspector",
        group: "Celestia Workspace",
        label: "Celestia: Toggle Right Inspector",
        hint: "Ctrl+\\ · Alt+]",
        icon: PanelRight,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().toggleRightInspector();
        },
      },
      {
        id: "cel-layout:bottom-drawer",
        group: "Celestia Workspace",
        label: "Celestia: Toggle Live Telemetry Drawer",
        hint: "Alt+T",
        icon: PanelBottom,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().toggleBottomDrawer();
        },
      },
      {
        id: "cel-layout:chamber",
        group: "Celestia Workspace",
        label: "Celestia: Open Sovereign Conversation Chamber",
        hint: "Alt+C",
        icon: MessageSquare,
        onSelect: () => {
          close();
          setNav("celestia");
          useWorkbenchStore.getState().openChamberSession?.("heavenly_principles");
          useCelestiaLayoutStore.getState().openChamberFor("heavenly_principles", "inspector");
        },
      },
      {
        id: "cel-layout:oversight",
        group: "Celestia Workspace",
        label: "Celestia: Open Oversight & Shared Blackboard",
        icon: Shield,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().setRightInspectorTab("oversight", true);
        },
      },
      {
        id: "cel-layout:quick-palette",
        group: "Celestia Workspace",
        label: "Celestia: Open Quick-Switch Palette",
        hint: "Alt+K",
        icon: Search,
        onSelect: () => {
          close();
          setNav("celestia");
          useCelestiaLayoutStore.getState().setQuickPaletteOpen(true);
        },
      }
    );

    // Recent unique workspaces
    const seenWs = new Set<string>();
    for (const t of threads) {
      if (t.workspace_path && !seenWs.has(t.workspace_path)) {
        seenWs.add(t.workspace_path);
        list.push({
          id: `ws:${t.workspace_path}`,
          group: "Workspaces",
          label: `Bind Workspace: ${t.workspace_path.split(/[\\/]/).pop() || t.workspace_path}`,
          hint: t.workspace_path,
          icon: FolderGit2,
          onSelect: () => {
            close();
            void setThreadWorkspace(runtime.active_thread_id || "default", t.workspace_path);
          },
        });
      }
    }

    // Automations
    for (const a of automations.slice(0, 12)) {
      list.push({
        id: `auto:${a.id}`,
        group: "Automations",
        label: `Run Automation: ${a.name}`,
        hint: a.trigger_type,
        icon: Workflow,
        onSelect: () => {
          close();
          void api.runAutomation(a.id);
        },
      });
    }

    // Threads
    for (const t of threads.slice(0, 30)) {
      list.push({
        id: `thr:${t.id}`,
        group: "Threads",
        label: t.title,
        hint: t.workspace_path ? t.workspace_path.split(/[\\/]/).pop() : undefined,
        icon: MessageSquare,
        onSelect: () => {
          close();
          void selectThread(t.id);
        },
      });
    }

    const q = query.trim().toLowerCase();
    const filtered = q
      ? list.filter(
          (i) =>
            i.label.toLowerCase().includes(q) ||
            (i.hint || "").toLowerCase().includes(q) ||
            i.group.toLowerCase().includes(q)
        )
      : list;

    // Append message search matches
    if (msgHits.length > 0) {
      for (const hit of msgHits.slice(0, 8)) {
        filtered.push({
          id: `hit:${hit.thread_id}:${hit.message_id ?? hit.snippet.slice(0, 12)}`,
          group: "Message Matches",
          label: hit.snippet,
          hint: hit.thread_title,
          icon: Search,
          onSelect: () => {
            close();
            void selectThread(hit.thread_id);
          },
        });
      }
    }

    return filtered;
  }, [
    automations,
    canvasOpen,
    createThread,
    injectComposerPrompt,
    models,
    msgHits,
    openCelestiaTab,
    openSettingsModal,
    query,
    runtime.active_thread_id,
    runtime.active_workspace_path,
    runtime.dnd_mode,
    runtime.trust_mode,
    selectThread,
    setCanvasOpen,
    setDndMode,
    setModelSelection,
    setNav,
    setOpen,
    setTheme,
    setThreadWorkspace,
    setTrustMode,
    threads,
  ]);

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  if (!open) return null;

  const grouped = new Map<string, Array<{ item: PaletteItem; globalIdx: number }>>();
  items.forEach((item, idx) => {
    const arr = grouped.get(item.group) || [];
    arr.push({ item, globalIdx: idx });
    grouped.set(item.group, arr);
  });

  return (
    <div
      className="fixed inset-0 z-50 bg-black/60 backdrop-blur-xs flex items-start justify-center pt-[12vh] px-4"
      role="dialog"
      aria-modal="true"
      aria-label="Command Palette"
      onClick={() => setOpen(false)}
    >
      <div
        className="w-full max-w-xl rounded-2xl glass-modal overflow-hidden flex flex-col max-h-[70vh]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-[var(--border-subtle)] flex items-center gap-2.5">
          <Search className="w-4 h-4 text-[var(--accent)] shrink-0" />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                setOpen(false);
              } else if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIdx((i) => (items.length ? (i + 1) % items.length : 0));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIdx((i) => (items.length ? (i - 1 + items.length) % items.length : 0));
              } else if (e.key === "Enter") {
                e.preventDefault();
                items[activeIdx]?.onSelect();
              }
            }}
            placeholder="Search threads, messages, switch models, themes, or run commands..."
            className="flex-1 bg-transparent text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] outline-none"
          />
          <kbd className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-muted)]">
            Esc
          </kbd>
        </div>

        <div className="flex-1 overflow-y-auto p-2 space-y-2">
          {items.length === 0 ? (
            <div className="py-8 text-center text-xs text-[var(--text-muted)]">No matching commands or threads.</div>
          ) : (
            Array.from(grouped.entries()).map(([groupName, entries]) => (
              <div key={groupName}>
                <div className="px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  {groupName}
                </div>
                {entries.map(({ item, globalIdx }) => {
                  const Icon = item.icon;
                  const active = globalIdx === activeIdx;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onMouseEnter={() => setActiveIdx(globalIdx)}
                      onClick={item.onSelect}
                      className={`w-full px-2.5 py-2 rounded-lg flex items-center justify-between gap-3 text-left text-xs transition ${
                        active
                          ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                          : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                      }`}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <Icon className={`w-3.5 h-3.5 shrink-0 ${active ? "text-[var(--accent)]" : "text-[var(--text-muted)]"}`} />
                        <span className="truncate font-medium">{item.label}</span>
                      </div>
                      {item.hint && (
                        <span className="text-[10px] font-mono text-[var(--text-muted)] shrink-0 max-w-[160px] truncate">
                          {item.hint}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
