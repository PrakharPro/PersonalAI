import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type KeyboardEvent,
} from "react";
import {
  AlertCircle,
  AppWindow,
  Camera,
  ChevronDown,
  CornerDownLeft,
  FileCode2,
  FileText,
  Globe,
  Loader2,
  Mic,
  Paperclip,
  Radio,
  Scale,
  Send,
  Shield,
  ShieldAlert,
  Sparkles,
  Square,
  Upload,
  VolumeX,
  Workflow,
  X,
  Zap,
} from "lucide-react";
import { api } from "../api";
import { isCelestiaPhaseTerminal, useCelestiaElapsed } from "../hooks/useCelestiaElapsed";
import { EntitySigil } from "./EntityVisuals";
import { useWorkbenchStore } from "../store";
import type { AttachmentMeta, TrustMode } from "../types";

const SHADE_MENTIONS = [
  { alias: "@heavenly_principles", entityId: "heavenly_principles", label: "@heavenly_principles — The Heavenly Principles", sub: "Autonomous Supreme Ruler of Celestia (@hp)" },
  { alias: "@logos", entityId: "reason", label: "@logos — Logos", sub: "Shade of Reason (ToT, Council, Research)" },
  { alias: "@asmoday", entityId: "space", label: "@asmoday — Asmoday", sub: "Shade of Space (FS, Git, Shell, Browser, GUI)" },
  { alias: "@istaroth", entityId: "time", label: "@istaroth — Istaroth", sub: "Shade of Time (Memory, RAG, Checkpoints, Foresight)" },
  { alias: "@naberius", entityId: "life", label: "@naberius — Naberius", sub: "Shade of Life (Tool Forge, Skills, Evolver, RSI)" },
  { alias: "@ronova", entityId: "death", label: "@ronova — Ronova", sub: "Shade of Death (Arena, Immune, Sentinel, Governor)" },
  { alias: "@gremory", entityId: "economy", label: "@gremory — Gremory", sub: "Shade of Economy (Soft Token Caps, Thrift Advisories, Bypass Dispensations)" },
] as const;

const SHADE_INLINE_RE = /^@(heavenly_principles|hp|celestia|throne|sovereign|logos|asmoday|istaroth|naberius|ronova|gremory|reason|space|time|life|death|economy)$/i;
const SHADE_DIRECTIVE_SUBMIT_RE = /^(\/(?:decree|council)(?:\s|$)|@(?:heavenly_principles|hp|celestia|throne|sovereign|logos|asmoday|istaroth|naberius|ronova|gremory|reason|space|time|life|death|economy)\b)/i;

const SLASH_COMMANDS = [
  { cmd: "/council", desc: "Convene the Council of Shades presided by The Heavenly Principles" },
  { cmd: "/decree", desc: "Convene all 5 execution Shades under The Heavenly Principles" },
  { cmd: "/throne", desc: "Open Throne of Celestia & Six Shades" },
  { cmd: "/conclave", desc: "Open Inter-Shade Conclaves & Logs" },
  { cmd: "/screen", desc: "Capture live screen screenshot" },
  { cmd: "/clear", desc: "Clear messages in current thread" },
  { cmd: "/runs", desc: "Open Runs & Execution Console" },
  { cmd: "/plan", desc: "Switch to Plan (read-only) mode" },
  { cmd: "/supervised", desc: "Switch to Supervised approval mode" },
  { cmd: "/auto", desc: "Switch to Full Auto mode" },
  { cmd: "/new", desc: "Create a new chat thread" },
  { cmd: "/dnd", desc: "Toggle Do Not Disturb" },
];

interface SuggestionItem {
  group: string;
  label: string;
  sub?: string;
  insert: string;
  icon: typeof FileCode2;
  entityId?: string;
}

const TRUST_META: Record<TrustMode, { label: string; color: string; icon: typeof Shield }> = {
  plan: { label: "Plan", color: "text-[var(--accent-2)] bg-[var(--accent-2)]/12 border-[var(--accent-2)]/30", icon: Shield },
  supervised: { label: "Supervised", color: "text-[var(--warn)] bg-[var(--warn)]/12 border-[var(--warn)]/30", icon: ShieldAlert },
  full_auto: { label: "Auto", color: "text-[var(--ok)] bg-[var(--ok)]/12 border-[var(--ok)]/30", icon: Sparkles },
};

const EFFORT_OPTIONS = [
  { id: "auto", label: "Auto" },
  { id: "none", label: "Instant" },
  { id: "low", label: "Low" },
  { id: "medium", label: "Medium" },
  { id: "high", label: "High" },
];

function VoiceWaveformCanvas({ level, recording }: { level: number; recording: boolean }) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const barsRef = useRef<number[]>(new Array(24).fill(0.12));

  useEffect(() => {
    let raf = 0;
    const render = () => {
      const c = canvasRef.current;
      if (!c) return;
      const ctx = c.getContext("2d");
      if (!ctx) return;
      const w = c.width;
      const h = c.height;
      ctx.clearRect(0, 0, w, h);

      const bars = barsRef.current;
      bars.shift();
      const target = Math.max(0.08, Math.min(1, level * 1.4 + (Math.random() * 0.14 * Math.max(0.25, level))));
      bars.push(target);

      const barW = 2.5;
      const gap = (w - bars.length * barW) / (bars.length - 1);
      ctx.fillStyle = recording ? "#f87171" : "#7c6cff";
      bars.forEach((val, idx) => {
        const bh = Math.max(3, Math.round(val * (h - 2)));
        const x = idx * (barW + gap);
        const y = Math.round((h - bh) / 2);
        ctx.beginPath();
        ctx.roundRect(x, y, barW, bh, 2);
        ctx.fill();
      });
      raf = window.requestAnimationFrame(render);
    };
    raf = window.requestAnimationFrame(render);
    return () => window.cancelAnimationFrame(raf);
  }, [level, recording]);

  return <canvas ref={canvasRef} width={112} height={22} className="shrink-0" />;
}

export function Composer() {
  const models = useWorkbenchStore((s) => s.models);
  const skills = useWorkbenchStore((s) => s.skills);
  const artifacts = useWorkbenchStore((s) => s.artifacts);
  const selectedProvider = useWorkbenchStore((s) => s.selectedProvider);
  const selectedModel = useWorkbenchStore((s) => s.selectedModel);
  const selectedEffort = useWorkbenchStore((s) => s.selectedEffort);
  const runtime = useWorkbenchStore((s) => s.runtime);
  const voiceState = useWorkbenchStore((s) => s.voiceState);
  const queuedPrompts = useWorkbenchStore((s) => s.queuedPrompts);
  const isThreadBusy = useWorkbenchStore((s) => Boolean(s.streamingId || s.statusText));

  const setModelSelection = useWorkbenchStore((s) => s.setModelSelection);
  const setEffortSelection = useWorkbenchStore((s) => s.setEffortSelection);
  const sendMessage = useWorkbenchStore((s) => s.sendMessage);
  const enqueuePrompt = useWorkbenchStore((s) => s.enqueuePrompt);
  const removeQueuedPrompt = useWorkbenchStore((s) => s.removeQueuedPrompt);
  const cancelChat = useWorkbenchStore((s) => s.cancelChat);
  const clearThread = useWorkbenchStore((s) => s.clearThread);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const setTrustMode = useWorkbenchStore((s) => s.setTrustMode);
  const cycleTrustMode = useWorkbenchStore((s) => s.cycleTrustMode);
  const setDndMode = useWorkbenchStore((s) => s.setDndMode);
  const createThread = useWorkbenchStore((s) => s.createThread);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const composerDraftNonce = useWorkbenchStore((s) => s.composerDraftNonce);
  const composerInjectedText = useWorkbenchStore((s) => s.composerInjectedText);
  const composerInjectedRef = useWorkbenchStore((s) => s.composerInjectedRef);
  const councilMode = useWorkbenchStore((s) => s.councilMode);
  const setCouncilMode = useWorkbenchStore((s) => s.setCouncilMode);
  const celestiaMode = useWorkbenchStore((s) => s.celestiaMode);
  const setCelestiaMode = useWorkbenchStore((s) => s.setCelestiaMode);
  const startTreeOfThought = useWorkbenchStore((s) => s.startTreeOfThought);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const appendLocalMessages = useWorkbenchStore((s) => s.appendLocalMessages);
  const [councilBusy, setCouncilBusy] = useState(false);

  const activeTotRun =
    celestiaRunOrder
      .map((id) => celestiaRuns[id])
      .find((r) => r && r.kind === "tot" && !isCelestiaPhaseTerminal(r.phase)) ?? null;
  const celestiaBusy = Boolean(activeTotRun);
  const totElapsed = useCelestiaElapsed(activeTotRun);

  const activeTid = runtime.active_thread_id || "default";

  const [text, setText] = useState("");
  const [attachments, setAttachments] = useState<AttachmentMeta[]>([]);
  const [uploadingCount, setUploadingCount] = useState(0);
  const [capturing, setCapturing] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [contextRefs, setContextRefs] = useState<string[]>([]);
  const [suggestions, setSuggestions] = useState<SuggestionItem[]>([]);
  const [activeSugIdx, setActiveSugIdx] = useState(0);
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [effortMenuOpen, setEffortMenuOpen] = useState(false);
  const [captureMenuOpen, setCaptureMenuOpen] = useState(false);
  const [modelSearch, setModelSearch] = useState("");

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const autocompleteSeqRef = useRef(0);
  const modelMenuRef = useRef<HTMLDivElement | null>(null);
  const effortMenuRef = useRef<HTMLDivElement | null>(null);
  const captureMenuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    autocompleteSeqRef.current += 1;
    setAttachments([]);
    setContextRefs([]);
    setUploadError(null);
    setUploadingCount(0);
    setSuggestions([]);
  }, [activeTid]);

  const lastInjectNonceRef = useRef(0);
  useEffect(() => {
    if (composerDraftNonce === 0 || composerDraftNonce === lastInjectNonceRef.current) return;
    lastInjectNonceRef.current = composerDraftNonce;
    if (composerInjectedText) {
      setText(composerInjectedText);
      window.setTimeout(() => textareaRef.current?.focus(), 20);
    }
    if (composerInjectedRef) {
      setContextRefs((prev) => (prev.includes(composerInjectedRef) ? prev : [...prev, composerInjectedRef]));
      window.setTimeout(() => textareaRef.current?.focus(), 20);
    }
  }, [composerDraftNonce, composerInjectedText, composerInjectedRef]);

  useEffect(() => {
    const onOutside = (e: MouseEvent) => {
      if (modelMenuRef.current && !modelMenuRef.current.contains(e.target as Node)) setModelMenuOpen(false);
      if (effortMenuRef.current && !effortMenuRef.current.contains(e.target as Node)) setEffortMenuOpen(false);
      if (captureMenuRef.current && !captureMenuRef.current.contains(e.target as Node)) setCaptureMenuOpen(false);
    };
    window.addEventListener("mousedown", onOutside);
    return () => window.removeEventListener("mousedown", onOutside);
  }, []);

  // Auto-resize textarea
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "40px";
    el.style.height = `${Math.min(200, Math.max(40, el.scrollHeight))}px`;
  }, [text]);

  const uploadFiles = useCallback(
    async (files: File[]) => {
      if (!files.length) return;
      setUploadError(null);
      setUploadingCount((c) => c + files.length);
      try {
        const res = await api.uploadAttachments(activeTid, files);
        if (res.attachments?.length) {
          setAttachments((prev) => [...prev, ...res.attachments]);
        }
      } catch (err) {
        setUploadError(err instanceof Error ? err.message : "Failed to upload file(s)");
      } finally {
        setUploadingCount((c) => Math.max(0, c - files.length));
      }
    },
    [activeTid]
  );

  const captureSnapshot = useCallback(
    async (scope: "screen" | "window") => {
      setCaptureMenuOpen(false);
      setCapturing(true);
      setUploadError(null);
      try {
        const res = await api.visionCapture(activeTid, scope);
        if (res.attachment) {
          setAttachments((prev) => [...prev, res.attachment]);
        }
      } catch (err) {
        setUploadError(err instanceof Error ? err.message : "Screen capture failed");
      } finally {
        setCapturing(false);
      }
    },
    [activeTid]
  );

  useEffect(() => {
    const onDropped = (ev: Event) => {
      const custom = ev as CustomEvent<File[]>;
      if (custom.detail?.length) void uploadFiles(custom.detail);
    };
    window.addEventListener("kiri:drop-files", onDropped);
    return () => window.removeEventListener("kiri:drop-files", onDropped);
  }, [uploadFiles]);

  const handleInputChange = async (val: string) => {
    const seq = ++autocompleteSeqRef.current;
    setText(val);
    const trimmed = val.trimStart();

    if (trimmed.startsWith("/") && !trimmed.includes(" ")) {
      setSuggestions(
        SLASH_COMMANDS.filter((c) => c.cmd.startsWith(trimmed.toLowerCase())).map((c) => ({
          group: "Commands",
          label: c.cmd,
          sub: c.desc,
          insert: c.cmd,
          icon: Zap,
        }))
      );
      setActiveSugIdx(0);
      return;
    }

    // Unified instant `@` context popover
    const atMatch = /@([a-zA-Z0-9_.:/\\-]*)$/.exec(val);
    if (atMatch) {
      const rawToken = atMatch[1] || "";
      const low = rawToken.toLowerCase();

      // Specific prefix lookups
      if (low.startsWith("window:")) {
        const q = rawToken.slice(7).toLowerCase();
        const res = await api.contextWindows().catch(() => ({ windows: [] }));
        if (seq !== autocompleteSeqRef.current) return;
        setSuggestions(
          res.windows
            .filter((w) => !q || `${w.process} ${w.title}`.toLowerCase().includes(q))
            .slice(0, 8)
            .map((w) => ({
              group: "Windows",
              label: w.process,
              sub: w.title,
              insert: `@window:${w.process}|${w.title}`,
              icon: AppWindow,
            }))
        );
        setActiveSugIdx(0);
        return;
      }

      if (low.startsWith("tab:")) {
        const q = rawToken.slice(4).toLowerCase();
        const res = await api.contextTabs().catch(() => ({ tabs: [] }));
        if (seq !== autocompleteSeqRef.current) return;
        setSuggestions(
          res.tabs
            .filter((t) => !q || `${t.title || ""} ${t.url || ""}`.toLowerCase().includes(q))
            .slice(0, 8)
            .map((t) => ({
              group: "Browser Tabs",
              label: t.title || t.url || "Tab",
              sub: t.url,
              insert: `@tab:${t.url || t.title || ""}`,
              icon: Globe,
            }))
        );
        setActiveSugIdx(0);
        return;
      }

      if (low.startsWith("file:") || rawToken.length >= 1) {
        const fileQ = low.startsWith("file:") ? rawToken.slice(5) : rawToken;
        const [fRes, wRes, tRes] = await Promise.all([
          api.contextFiles(runtime.active_workspace_path, fileQ).catch(() => ({ files: [] })),
          rawToken.length <= 2 ? api.contextWindows().catch(() => ({ windows: [] })) : Promise.resolve({ windows: [] }),
          rawToken.length <= 2 ? api.contextTabs().catch(() => ({ tabs: [] })) : Promise.resolve({ tabs: [] }),
        ]);
        if (seq !== autocompleteSeqRef.current) return;

        const out: SuggestionItem[] = [];
        if (!low.startsWith("file:")) {
          for (const sh of SHADE_MENTIONS) {
            if (
              sh.alias.slice(1).includes(low) ||
              sh.label.toLowerCase().includes(low) ||
              (sh.entityId === "heavenly_principles" && ("hp".includes(low) || "celestia".includes(low) || "throne".includes(low)))
            ) {
              out.push({
                group: "Celestia Pantheon",
                label: sh.label,
                sub: sh.sub,
                insert: sh.alias,
                icon: Sparkles,
                entityId: sh.entityId,
              });
            }
          }
        }
        for (const f of fRes.files.slice(0, 10)) {
          out.push({
            group: "Files",
            label: f.rel_path || f.name,
            sub: f.is_dir ? "Folder" : undefined,
            insert: `@file:${f.path}`,
            icon: FileCode2,
          });
        }
        if (!low.startsWith("file:")) {
          for (const w of wRes.windows.slice(0, 3)) {
            out.push({
              group: "Windows",
              label: w.process,
              sub: w.title,
              insert: `@window:${w.process}|${w.title}`,
              icon: AppWindow,
            });
          }
          for (const t of tRes.tabs.slice(0, 3)) {
            out.push({
              group: "Browser Tabs",
              label: t.title || "Tab",
              sub: t.url,
              insert: `@tab:${t.url || t.title || ""}`,
              icon: Globe,
            });
          }
          for (const sk of skills.filter((s) => s.name.toLowerCase().includes(low)).slice(0, 3)) {
            out.push({
              group: "Skills",
              label: sk.name,
              sub: sk.description,
              insert: `@skill:${sk.slug}`,
              icon: Workflow,
            });
          }
          for (const ar of artifacts.filter((a) => (a.title || "").toLowerCase().includes(low)).slice(0, 2)) {
            out.push({
              group: "Artifacts",
              label: ar.title || ar.kind,
              sub: ar.language,
              insert: `@artifact:${ar.title || ar.id || "latest"}`,
              icon: Sparkles,
            });
          }
        }
        setSuggestions(out);
        setActiveSugIdx(0);
        return;
      }

      // Bare `@`: show quick categorized menu (including v11 Five Shades + v6 @codebase & @docs RAG context chips)
      const out: SuggestionItem[] = [
        ...SHADE_MENTIONS.map((sh) => ({
          group: "Celestia Pantheon",
          label: sh.label,
          sub: sh.sub,
          insert: sh.alias,
          icon: Sparkles,
          entityId: sh.entityId,
        })),
        { group: "Knowledge RAG", label: "@codebase", sub: "Semantic search indexed workspace codebase", insert: "@codebase", icon: Sparkles },
        { group: "Knowledge RAG", label: "@docs", sub: "Semantic search pinned local docs folders", insert: "@docs", icon: FileText },
        { group: "Context", label: "@file:", sub: "Search workspace files", insert: "@file:", icon: FileCode2 },
        { group: "Context", label: "@window:", sub: "Attach active desktop window", insert: "@window:", icon: AppWindow },
        { group: "Context", label: "@tab:", sub: "Attach live browser tab", insert: "@tab:", icon: Globe },
      ];
      for (const sk of skills.slice(0, 4)) {
        out.push({
          group: "Skills",
          label: sk.name,
          sub: sk.slug,
          insert: `@skill:${sk.slug}`,
          icon: Workflow,
        });
      }
      setSuggestions(out);
      setActiveSugIdx(0);
      return;
    }

    if (seq === autocompleteSeqRef.current) setSuggestions([]);
  };

  const applySuggestion = (insert: string) => {
    if (insert.startsWith("/")) {
      setText(insert + " ");
      setSuggestions([]);
      textareaRef.current?.focus();
      return;
    }
    if (SHADE_INLINE_RE.test(insert)) {
      setText((prev) => prev.replace(/@[a-zA-Z0-9_.:/\\-]*$/, `${insert} `));
      setSuggestions([]);
      textareaRef.current?.focus();
      return;
    }
    if (insert === "@file:" || insert === "@window:" || insert === "@tab:") {
      setText((prev) => prev.replace(/@[a-zA-Z0-9_.:/\\-]*$/, insert));
      void handleInputChange(text.replace(/@[a-zA-Z0-9_.:/\\-]*$/, insert));
      textareaRef.current?.focus();
      return;
    }
    setContextRefs((prev) => (prev.includes(insert) ? prev : [...prev, insert]));
    setText((prev) => prev.replace(/@[a-zA-Z0-9_.:/\\-]*$/, "").trimEnd() + " ");
    setSuggestions([]);
    textareaRef.current?.focus();
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (const item of Array.from(items)) {
      if (item.kind === "file") {
        const f = item.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length > 0) {
      e.preventDefault();
      void uploadFiles(files);
    }
  };

  const submit = async () => {
    const clean = text.trim();
    if (!clean && attachments.length === 0) return;

    const lower = clean.toLowerCase();
    if (lower === "/plan") {
      await setTrustMode("plan");
      setText("");
      return;
    }
    if (lower === "/supervised") {
      await setTrustMode("supervised");
      setText("");
      return;
    }
    if (lower === "/auto") {
      await setTrustMode("full_auto");
      setText("");
      return;
    }
    if (lower === "/new") {
      await createThread("New Chat");
      setText("");
      return;
    }
    if (lower === "/clear") {
      await clearThread(activeTid);
      setText("");
      return;
    }
    if (lower === "/runs") {
      setNav("runs");
      setText("");
      return;
    }
    if (lower === "/throne") {
      openCelestiaTab("throne");
      setText("");
      return;
    }
    if (lower === "/conclave" || lower === "/conclaves") {
      openCelestiaTab("conclaves");
      setText("");
      return;
    }
    if (lower === "/parliament" || lower === "/laws") {
      openCelestiaTab("parliament");
      setText("");
      return;
    }
    if (lower === "/dnd") {
      await setDndMode(!runtime.dnd_mode);
      setText("");
      return;
    }
    if (lower === "/screen") {
      setText("");
      void captureSnapshot("screen");
      return;
    }

    const payload = {
      text: clean,
      attachments: [...attachments],
      context_refs: [...contextRefs],
    };
    setText("");
    setAttachments([]);
    setContextRefs([]);
    setSuggestions([]);
    setUploadError(null);

    const isShadeDirective = SHADE_DIRECTIVE_SUBMIT_RE.test(payload.text);

    if (celestiaMode && payload.text && !isShadeDirective) {
      setCelestiaMode(false);
      appendLocalMessages(
        [{ id: `local_celestia_u_${Date.now()}`, role: "user", content: `[Celestia] ${payload.text}`, created_at: new Date().toISOString() }],
        activeTid
      );
      const rid = await startTreeOfThought({
        problem: payload.text,
        branches: 3,
        depth: 2,
        verify: true,
        workspace: runtime.active_workspace_path || undefined,
        threadId: activeTid,
        persistChat: true,
      });
      if (!rid) {
        setUploadError("Celestia Tree-of-Thought failed to start");
      }
      return;
    }

    if (councilMode && payload.text && !isShadeDirective) {
      setCouncilMode(false);
      setCouncilBusy(true);
      const councilPayload = { ...payload, text: `/council ${payload.text}` };
      try {
        if (isThreadBusy) {
          enqueuePrompt(councilPayload);
        } else {
          await sendMessage(councilPayload);
        }
      } finally {
        setCouncilBusy(false);
      }
      return;
    }

    if (isThreadBusy) {
      enqueuePrompt(payload);
    } else {
      await sendMessage(payload);
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Tab" && e.shiftKey) {
      e.preventDefault();
      void cycleTrustMode();
      return;
    }
    if (suggestions.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActiveSugIdx((i) => (i + 1) % suggestions.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setActiveSugIdx((i) => (i - 1 + suggestions.length) % suggestions.length);
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        applySuggestion((suggestions[activeSugIdx] || suggestions[0]).insert);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setSuggestions([]);
        return;
      }
    }

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  const configuredProviders = models.filter((m) => m.configured);
  const currentModelLabel = (() => {
    if (!selectedProvider || !selectedModel) return "Auto Router";
    const prov = models.find((p) => p.id === selectedProvider);
    const opt = prov?.model_options?.find((o) => o.id === selectedModel);
    return opt?.label || selectedModel;
  })();
  const trustMeta = TRUST_META[runtime.trust_mode] || TRUST_META.full_auto;
  const TrustIcon = trustMeta.icon;

  return (
    <div
      className="px-3 sm:px-4 md:px-8 pb-4 pt-2 shrink-0 relative"
      onDragOver={(e: DragEvent<HTMLDivElement>) => {
        e.preventDefault();
        if (!isDragging) setIsDragging(true);
      }}
      onDragLeave={(e: DragEvent<HTMLDivElement>) => {
        e.preventDefault();
        setIsDragging(false);
      }}
      onDrop={(e: DragEvent<HTMLDivElement>) => {
        e.preventDefault();
        setIsDragging(false);
        const files = Array.from(e.dataTransfer?.files || []);
        if (files.length) void uploadFiles(files);
      }}
    >
      {isDragging && (
        <div className="absolute inset-2 z-30 rounded-2xl border-2 border-dashed border-[var(--accent)] bg-[var(--accent-soft)] backdrop-blur-sm flex items-center justify-center gap-2 text-xs font-semibold text-[var(--accent)] pointer-events-none">
          <Upload className="w-4 h-4" /> Drop files or images to attach
        </div>
      )}

      <div className="max-w-3xl mx-auto relative space-y-2">
        {/* Queued follow-up prompts while streaming */}
        {queuedPrompts.length > 0 && (
          <div className="space-y-1">
            {queuedPrompts.map((qp) => (
              <div
                key={qp.id}
                className="px-3 py-1.5 rounded-lg bg-[var(--accent-soft)] border border-[var(--accent)]/30 flex items-center justify-between gap-2 text-xs"
              >
                <span className="inline-flex items-center gap-2 min-w-0">
                  <CornerDownLeft className="w-3 h-3 text-[var(--accent)] shrink-0" />
                  <span className="text-[10px] font-semibold uppercase text-[var(--accent)] shrink-0">Queued</span>
                  <span className="truncate text-[var(--text-primary)]">{qp.text}</span>
                </span>
                <button
                  type="button"
                  onClick={() => removeQueuedPrompt(qp.id, activeTid)}
                  className="p-0.5 rounded hover:bg-black/20 text-[var(--text-muted)]"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* Unified Autocomplete Popover */}
        {suggestions.length > 0 && (
          <div
            role="listbox"
            aria-label="Autocomplete suggestions"
            className="absolute bottom-full left-0 right-0 mb-2 rounded-xl glass-panel overflow-hidden z-30 max-h-64 overflow-y-auto p-1"
          >
            {suggestions.map((s, idx) => {
              const Icon = s.icon;
              const selected = idx === activeSugIdx;
              return (
                <button
                  key={`${s.group}:${s.insert}:${idx}`}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onMouseEnter={() => setActiveSugIdx(idx)}
                  onClick={() => applySuggestion(s.insert)}
                  className={`w-full px-2.5 py-1.5 rounded-lg flex items-center justify-between gap-2 text-xs text-left transition ${
                    selected
                      ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
                      : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  <div className="flex items-center gap-2 min-w-0">
                    {s.entityId ? (
                      <EntitySigil entityId={s.entityId} size={14} className="shrink-0" />
                    ) : (
                      <Icon className={`w-3.5 h-3.5 shrink-0 ${selected ? "text-[var(--accent)]" : "text-[var(--text-muted)]"}`} />
                    )}
                    <span className="font-mono font-medium truncate">{s.label}</span>
                    {s.sub && <span className="text-[11px] text-[var(--text-muted)] truncate">{s.sub}</span>}
                  </div>
                  <span className="text-[9.5px] uppercase tracking-wider text-[var(--text-muted)] shrink-0">
                    {s.group}
                  </span>
                </button>
              );
            })}
          </div>
        )}

        {uploadError && (
          <div className="px-3 py-2 rounded-xl bg-[var(--danger)]/15 border border-[var(--danger)]/35 flex items-center justify-between text-xs text-[var(--danger)]">
            <span className="flex items-center gap-1.5">
              <AlertCircle className="w-3.5 h-3.5 shrink-0" />
              {uploadError}
            </span>
            <button type="button" onClick={() => setUploadError(null)}>
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {/* Live Voice Waveform Bar */}
        {(voiceState.state !== "idle" || voiceState.live_mode) && (
          <div className="px-3 py-1.5 rounded-xl bg-[var(--accent-soft)] border border-[var(--accent)]/40 flex items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-2.5 min-w-0">
              {voiceState.state === "transcribing" ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0" />
              ) : (
                <span
                  className={`w-2 h-2 rounded-full shrink-0 ${
                    voiceState.state === "recording"
                      ? "bg-[var(--danger)] animate-pulse"
                      : "bg-[var(--accent)] animate-pulse"
                  }`}
                />
              )}
              <span className="font-medium text-[var(--text-primary)] truncate">
                {voiceState.state === "recording"
                  ? "Recording — click mic to send"
                  : voiceState.state === "transcribing"
                  ? "Transcribing..."
                  : voiceState.state === "speaking"
                  ? "Kiri is speaking..."
                  : "Live Voice: Listening"}
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <VoiceWaveformCanvas level={voiceState.level} recording={voiceState.state === "recording"} />
              {voiceState.state === "speaking" && (
                <button
                  type="button"
                  onClick={() => void api.voiceBargeIn()}
                  className="px-2 py-0.5 rounded-md bg-black/30 hover:bg-black/50 text-[var(--text-primary)] inline-flex items-center gap-1"
                >
                  <VolumeX className="w-3 h-3" /> Stop
                </button>
              )}
            </div>
          </div>
        )}

        {/* Main Composer Shell */}
        <div className="rounded-2xl bg-[var(--bg-elevated)] border border-[var(--border-strong)] focus-within:border-[var(--accent)]/80 shadow-[var(--specular-inset),var(--shadow-popover)] transition p-2.5 space-y-2">
          {/* Live Celestia ToT Background Progress Pill */}
          {activeTotRun && (
            <div className="flex items-center justify-between gap-2 px-2.5 py-1 rounded-lg text-[11px] bg-amber-500/10 border border-amber-400/25">
              <span className="inline-flex items-center gap-1.5 text-amber-200 min-w-0 truncate">
                <Loader2 className="w-3 h-3 animate-spin shrink-0" />
                <span className="font-medium shrink-0">Logos ToT</span>
                <span className="truncate text-amber-100/85">{activeTotRun.statusDetail || activeTotRun.phase}</span>
                <span className="font-mono text-[10px] text-amber-300/80 shrink-0">{totElapsed.formatted}</span>
              </span>
              <button
                type="button"
                onClick={() => void cancelCelestiaRun(activeTotRun.runId)}
                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-300 hover:bg-rose-500/25 shrink-0"
              >
                <Square className="w-2.5 h-2.5" />
                Stop
              </button>
            </div>
          )}

          {/* One-Shot Armed Mode Banner */}
          {(councilMode || celestiaMode) && (
            <div className="flex items-center justify-between gap-2 px-2.5 py-1 rounded-lg text-[11px] bg-white/[0.04] border border-white/10">
              <span className={councilMode ? "text-[var(--accent)] font-medium" : "text-amber-300 font-medium"}>
                {councilMode
                  ? "Council of Shades armed (one-shot) — The Heavenly Principles & relevant Shades will deliberate"
                  : "Logos Tree-of-Thought armed (one-shot) — branches hypotheses & verifies code"}
              </span>
              <button
                type="button"
                onClick={() => {
                  setCouncilMode(false);
                  setCelestiaMode(false);
                }}
                className="text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                aria-label="Cancel armed mode"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {/* Attachment & Context Pill Tray */}
          {(attachments.length > 0 || contextRefs.length > 0 || uploadingCount > 0 || capturing) && (
            <div className="flex flex-wrap items-center gap-1.5 px-1">
              {contextRefs.map((r) => (
                <span
                  key={r}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-mono bg-[var(--accent-soft)] text-[var(--accent)] border border-[var(--accent)]/25"
                >
                  <span className="max-w-[200px] truncate">{r}</span>
                  <button type="button" onClick={() => setContextRefs((p) => p.filter((x) => x !== r))}>
                    <X className="w-3 h-3" />
                  </button>
                </span>
              ))}

              {attachments.map((a, idx) => (
                <div
                  key={a.id || idx}
                  className="inline-flex items-center gap-1.5 pr-1.5 pl-1 py-0.5 rounded-lg text-[11px] bg-[var(--bg-panel)] border border-[var(--border-strong)]"
                >
                  {a.kind === "image" && (a.preview_url || a.url || a.data_url) ? (
                    <button
                      type="button"
                      onClick={() =>
                        openArtifact(
                          {
                            kind: "image",
                            title: a.name,
                            language: "text",
                            file_path: "",
                            content: "",
                            preview_url: a.preview_url || a.url || a.data_url,
                          },
                          "preview"
                        )
                      }
                      className="rounded overflow-hidden"
                    >
                      <img
                        src={a.preview_url || a.url || a.data_url}
                        alt={a.name}
                        className="w-8 h-6 object-cover rounded"
                      />
                    </button>
                  ) : (
                    <FileText className="w-3.5 h-3.5 text-[var(--text-muted)] ml-1" />
                  )}
                  <span className="max-w-[140px] truncate font-mono">{a.name}</span>
                  <button
                    type="button"
                    aria-label={`Remove attachment ${a.name}`}
                    onClick={() => setAttachments((p) => p.filter((_, i) => i !== idx))}
                    className="text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                  >
                    <X className="w-3 h-3" />
                  </button>
                </div>
              ))}

              {(uploadingCount > 0 || capturing) && (
                <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md text-[11px] bg-[var(--bg-panel)] text-[var(--text-secondary)]">
                  <Loader2 className="w-3 h-3 animate-spin text-[var(--accent)]" />
                  {capturing ? "Capturing..." : `Uploading ${uploadingCount}...`}
                </span>
              )}
            </div>
          )}

          <textarea
            ref={textareaRef}
            value={text}
            onChange={(e) => void handleInputChange(e.target.value)}
            onKeyDown={onKeyDown}
            onPaste={handlePaste}
            rows={1}
            aria-label="Chat message input"
            placeholder={
              isThreadBusy
                ? "Type to queue a follow-up prompt while Kiri works..."
                : "Ask Kiri anything... (@ for context, / for commands, paste or drop files)"
            }
            className="w-full bg-transparent resize-none outline-none text-[13.75px] px-1 text-[var(--text-primary)] placeholder:text-[var(--text-muted)] min-h-[40px] max-h-[200px] overflow-y-auto select-text"
          />

          {/* Clean Bottom Control Strip */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1.5 border-t border-[var(--border-subtle)]">
            <div className="flex items-center gap-1 flex-wrap">
              {/* Cursor-style Trust Mode Cycle Pill */}
              <button
                type="button"
                onClick={() => void cycleTrustMode()}
                title="Cycle Trust Mode (Shift+Tab): Plan → Supervised → Auto"
                className={`h-7 px-2 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1 transition ${trustMeta.color}`}
              >
                <TrustIcon className="w-3 h-3" />
                {trustMeta.label}
              </button>

              {/* Council of Shades Toggle (one-shot) */}
              <button
                type="button"
                onClick={() => setCouncilMode(!councilMode)}
                aria-pressed={councilMode}
                title="One-shot Council of Shades (relevant Shades deliberate + The Heavenly Principles rules)"
                className={`h-7 px-2 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1 transition ${
                  councilMode
                    ? "bg-[var(--accent-soft)] border-[var(--accent)] text-[var(--accent)] shadow-[0_0_12px_rgba(124,108,255,0.35)]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Scale className="w-3 h-3" />
                {councilBusy ? "Council..." : "Council"}
              </button>

              {/* Celestia Tree-of-Thought Toggle */}
              <button
                type="button"
                onClick={() => setCelestiaMode(!celestiaMode)}
                aria-pressed={celestiaMode}
                title="Toggle Celestia Tree-of-Thought Reasoner (Best-of-N branching + verification)"
                className={`h-7 px-2 rounded-lg border text-[11px] font-medium inline-flex items-center gap-1 transition ${
                  celestiaMode
                    ? "bg-amber-500/15 border-amber-400 text-amber-300 shadow-[0_0_14px_rgba(251,191,36,0.35)]"
                    : "border-[var(--border-subtle)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Sparkles className="w-3 h-3" />
                {celestiaBusy ? "Celestia..." : "Celestia"}
              </button>

              {/* Grouped Model Switcher Popover */}
              <div ref={modelMenuRef} className="relative">
                <button
                  type="button"
                  onClick={() => setModelMenuOpen((v) => !v)}
                  className="h-7 px-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)] hover:border-[var(--border-strong)] text-[11px] font-medium text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1 max-w-[170px] transition"
                >
                  <span className="truncate">{currentModelLabel}</span>
                  <ChevronDown className="w-3 h-3 shrink-0 opacity-70" />
                </button>
                {modelMenuOpen && (
                  <div className="absolute bottom-full left-0 mb-2 w-72 rounded-xl glass-panel p-2 space-y-1.5 z-40 text-xs">
                    <input
                      autoFocus
                      value={modelSearch}
                      onChange={(e) => setModelSearch(e.target.value)}
                      placeholder="Filter models..."
                      className="w-full px-2 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] outline-none"
                    />
                    <div className="max-h-60 overflow-y-auto space-y-1">
                      <button
                        type="button"
                        onClick={() => {
                          setModelSelection("", "");
                          setModelMenuOpen(false);
                        }}
                        className={`w-full px-2 py-1.5 rounded-lg text-left flex items-center justify-between ${
                          !selectedProvider ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium" : "hover:bg-[var(--bg-hover)]"
                        }`}
                      >
                        Auto Router
                        <span className="text-[10px] font-mono opacity-70">Default</span>
                      </button>
                      {configuredProviders.map((p) => {
                        const opts = (p.model_options?.length ? p.model_options : p.models.map((m) => ({ id: m, label: m }))).filter(
                          (o) => !modelSearch.trim() || `${p.label} ${o.label} ${o.id}`.toLowerCase().includes(modelSearch.toLowerCase())
                        );
                        if (opts.length === 0) return null;
                        return (
                          <div key={p.id} className="pt-1">
                            <div className="px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)] flex items-center justify-between gap-2">
                              <span>{p.label}</span>
                              {p.id === "agy" && (
                                <span className="px-1 py-0 rounded bg-emerald-500/15 border border-emerald-400/30 text-[9px] text-emerald-300 normal-case">
                                  Coding Agent
                                </span>
                              )}
                            </div>
                            {opts.map((m) => {
                              const active = selectedProvider === p.id && selectedModel === m.id;
                              return (
                                <button
                                  key={`${p.id}::${m.id}`}
                                  type="button"
                                  onClick={() => {
                                    setModelSelection(p.id, m.id);
                                    setModelMenuOpen(false);
                                  }}
                                  className={`w-full px-2 py-1.5 rounded-lg text-left flex items-center justify-between gap-2 ${
                                    active ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium" : "hover:bg-[var(--bg-hover)]"
                                  }`}
                                >
                                  <span className="truncate">{m.label}</span>
                                  {"tier" in m && typeof m.tier === "string" && m.tier && (
                                    <span className="text-[9.5px] font-mono px-1 rounded bg-[var(--bg-base)] text-[var(--text-muted)]">
                                      {m.tier}
                                    </span>
                                  )}
                                </button>
                              );
                            })}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>

              {/* Effort Popover */}
              <div ref={effortMenuRef} className="relative">
                <button
                  type="button"
                  onClick={() => setEffortMenuOpen((v) => !v)}
                  className="h-7 px-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-panel)] hover:border-[var(--border-strong)] text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1 transition"
                >
                  <span>{EFFORT_OPTIONS.find((e) => e.id === selectedEffort)?.label || "Auto"}</span>
                  <ChevronDown className="w-3 h-3 opacity-70" />
                </button>
                {effortMenuOpen && (
                  <div className="absolute bottom-full left-0 mb-2 w-32 rounded-xl glass-panel p-1 z-40 text-xs">
                    {EFFORT_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() => {
                          setEffortSelection(opt.id);
                          setEffortMenuOpen(false);
                        }}
                        className={`w-full px-2.5 py-1.5 rounded-lg text-left ${
                          selectedEffort === opt.id
                            ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                            : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                        }`}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {/* Screen / Window Instant Capture */}
              <div ref={captureMenuRef} className="relative">
                <button
                  type="button"
                  disabled={capturing}
                  onClick={() => setCaptureMenuOpen((v) => !v)}
                  className="h-7 w-7 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center justify-center transition"
                  title="Capture Screen or Active Window"
                >
                  {capturing ? <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)]" /> : <Camera className="w-4 h-4" />}
                </button>
                {captureMenuOpen && (
                  <div className="absolute bottom-full left-0 mb-2 w-48 rounded-xl glass-panel p-1 z-40 text-xs">
                    <button
                      type="button"
                      onClick={() => void captureSnapshot("screen")}
                      className="w-full px-2.5 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                    >
                      <Camera className="w-3.5 h-3.5 text-[var(--accent)]" />
                      Capture Full Screen
                    </button>
                    <button
                      type="button"
                      onClick={() => void captureSnapshot("window")}
                      className="w-full px-2.5 py-1.5 rounded-lg hover:bg-[var(--bg-hover)] flex items-center gap-2 text-left"
                    >
                      <AppWindow className="w-3.5 h-3.5 text-[var(--accent-2)]" />
                      Capture Active Window
                    </button>
                  </div>
                )}
              </div>

              <label
                className="h-7 w-7 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center justify-center cursor-pointer transition"
                title="Attach files or images"
              >
                <Paperclip className="w-4 h-4" />
                <input
                  type="file"
                  multiple
                  aria-label="Attach files or images"
                  className="hidden"
                  onChange={(e) => {
                    const files = Array.from(e.target.files || []);
                    e.target.value = "";
                    if (files.length) void uploadFiles(files);
                  }}
                />
              </label>

              <button
                type="button"
                onClick={() => void api.voicePtt(voiceState.state !== "recording")}
                className={`h-7 w-7 rounded-lg inline-flex items-center justify-center transition ${
                  voiceState.state === "recording"
                    ? "bg-[var(--danger)]/20 text-[var(--danger)] animate-pulse"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
                title="Push-to-Talk Voice (Ctrl+Alt+V)"
              >
                {voiceState.state === "recording" ? <Square className="w-3.5 h-3.5 fill-current" /> : <Mic className="w-4 h-4" />}
              </button>

              <button
                type="button"
                onClick={() => void api.voiceLive(!voiceState.live_mode)}
                className={`h-7 w-7 rounded-lg inline-flex items-center justify-center transition ${
                  voiceState.live_mode
                    ? "bg-[var(--ok)]/20 text-[var(--ok)]"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
                title="Hands-Free Live Voice Mode"
              >
                <Radio className="w-4 h-4" />
              </button>
            </div>

            <div className="flex items-center gap-1.5">
              {isThreadBusy && (
                <button
                  type="button"
                  aria-label="Stop generating response"
                  onClick={() => void cancelChat(activeTid)}
                  className="h-7 px-3 rounded-lg bg-[var(--danger)]/15 border border-[var(--danger)]/40 text-[var(--danger)] text-xs font-semibold inline-flex items-center gap-1.5 hover:bg-[var(--danger)]/25 transition"
                >
                  <Square className="w-3 h-3 fill-current" />
                  Stop
                </button>
              )}

              <button
                type="button"
                aria-label="Send message"
                disabled={uploadingCount > 0 || (!text.trim() && attachments.length === 0)}
                onClick={() => void submit()}
                className="h-7 px-3 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center gap-1.5 hover:opacity-90 disabled:opacity-40 transition"
              >
                <Send className="w-3 h-3" />
                {isThreadBusy ? "Queue" : "Send"}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
