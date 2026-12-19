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
  Camera,
  FileText,
  Loader2,
  Mic,
  Paperclip,
  Radio,
  Send,
  Square,
  Upload,
  VolumeX,
  X,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { AttachmentMeta, TrustMode } from "../types";

const SLASH_COMMANDS = [
  { cmd: "/screen", desc: "Arm live screen snapshot for next message" },
  { cmd: "/clear", desc: "Clear messages in the current thread" },
  { cmd: "/runs", desc: "Open Live Runs & Background Tasks view" },
  { cmd: "/plan", desc: "Switch to Plan (read-only) mode" },
  { cmd: "/supervised", desc: "Switch to Supervised approval mode" },
  { cmd: "/auto", desc: "Switch to Full Auto mode" },
  { cmd: "/trust", desc: "Set trust mode: /trust plan|supervised|full_auto" },
  { cmd: "/model", desc: "Focus or switch model override" },
  { cmd: "/new", desc: "Create a new chat thread" },
  { cmd: "/dnd", desc: "Toggle Do Not Disturb" },
  { cmd: "/help", desc: "Show available slash commands & shortcuts" },
];

export function Composer() {
  const {
    models,
    selectedProvider,
    selectedModel,
    selectedEffort,
    setModelSelection,
    setEffortSelection,
    sendMessage,
    cancelChat,
    clearThread,
    setNav,
    setTrustMode,
    setDndMode,
    createThread,
    runtime,
    voiceState,
    streamingId,
    statusText,
  } = useWorkbenchStore();

  const activeTid = runtime.active_thread_id || "default";
  const isThreadBusy = Boolean(streamingId || statusText);

  const [text, setText] = useState("");
  const [includeVision, setIncludeVision] = useState(false);
  const [attachments, setAttachments] = useState<AttachmentMeta[]>([]);
  const [uploadingCount, setUploadingCount] = useState(0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [helpNotice, setHelpNotice] = useState<string | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [contextRefs, setContextRefs] = useState<string[]>([]);
  const [suggestions, setSuggestions] = useState<Array<{ label: string; insert: string }>>([]);
  const [activeSugIdx, setActiveSugIdx] = useState(0);

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const modelSelectRef = useRef<HTMLSelectElement | null>(null);
  const autocompleteSeqRef = useRef(0);

  // Reset thread-scoped draft attachments/screen-snapshot/errors when switching threads
  useEffect(() => {
    autocompleteSeqRef.current += 1;
    setAttachments([]);
    setContextRefs([]);
    setIncludeVision(false);
    setUploadError(null);
    setUploadingCount(0);
    setSuggestions([]);
    setHelpNotice(null);
  }, [activeTid]);

  // Auto-resize textarea between 44px and 200px
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "44px";
    const next = Math.min(200, Math.max(44, el.scrollHeight));
    el.style.height = `${next}px`;
  }, [text]);

  const uploadFiles = useCallback(
    async (files: File[]) => {
      if (!files.length) return;
      setUploadError(null);
      setUploadingCount((c) => c + files.length);
      try {
        const res = await api.uploadAttachments(activeTid, files);
        if (res.attachments && res.attachments.length > 0) {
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

  // Allow drops from ChatStage/main container
  useEffect(() => {
    const onDropped = (ev: Event) => {
      const custom = ev as CustomEvent<File[]>;
      if (custom.detail && custom.detail.length > 0) {
        void uploadFiles(custom.detail);
      }
    };
    window.addEventListener("kiri:drop-files", onDropped);
    return () => window.removeEventListener("kiri:drop-files", onDropped);
  }, [uploadFiles]);

  const handleInputChange = async (val: string) => {
    const seq = ++autocompleteSeqRef.current;
    setText(val);
    setHelpNotice(null);
    const trimmed = val.trimStart();
    if (trimmed.startsWith("/") && !trimmed.includes(" ")) {
      const matches = SLASH_COMMANDS.filter((c) => c.cmd.startsWith(trimmed.toLowerCase())).map((c) => ({
        label: `${c.cmd} — ${c.desc}`,
        insert: c.cmd,
      }));
      setSuggestions(matches);
      setActiveSugIdx(0);
      return;
    }

    const atMatch = /@(file|window|tab)(?::([^\s]*))?$/i.exec(val);
    if (atMatch) {
      const kind = atMatch[1].toLowerCase();
      const q = atMatch[2] || "";
      try {
        if (kind === "window") {
          const res = await api.contextWindows();
          if (seq !== autocompleteSeqRef.current) return;
          setSuggestions(
            res.windows.slice(0, 8).map((w) => ({
              label: `Window: ${w.process} — ${w.title}`,
              insert: `@window:${w.process}|${w.title}`,
            }))
          );
          setActiveSugIdx(0);
          return;
        }
        if (kind === "tab") {
          const res = await api.contextTabs();
          if (seq !== autocompleteSeqRef.current) return;
          setSuggestions(
            res.tabs.slice(0, 8).map((t) => ({
              label: `Tab: ${t.title || t.url || "untitled"}`,
              insert: `@tab:${t.url || t.title || ""}`,
            }))
          );
          setActiveSugIdx(0);
          return;
        }
        if (kind === "file") {
          const res = await api.contextFiles(runtime.active_workspace_path, q);
          if (seq !== autocompleteSeqRef.current) return;
          setSuggestions(
            res.files.slice(0, 10).map((f) => ({
              label: `${f.is_dir ? "📁" : "📄"} ${f.name}`,
              insert: `@file:${f.path}`,
            }))
          );
          setActiveSugIdx(0);
          return;
        }
      } catch {
        // ignore autocomplete errors
      }
    }
    if (seq === autocompleteSeqRef.current) {
      setSuggestions([]);
    }
  };

  const applySuggestion = (insert: string) => {
    if (insert.startsWith("/")) {
      setText(insert + (insert === "/trust" || insert === "/model" ? " " : ""));
      setSuggestions([]);
      textareaRef.current?.focus();
      return;
    }
    setContextRefs((prev) => (prev.includes(insert) ? prev : [...prev, insert]));
    setText((prev) => prev.replace(/@(file|window|tab)(?::[^\s]*)?$/i, "").trimEnd() + " ");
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

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (!isDragging) setIsDragging(true);
  };

  const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
  };

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.stopPropagation();
    setIsDragging(false);
    const files = Array.from(e.dataTransfer?.files || []);
    if (files.length > 0) {
      void uploadFiles(files);
    }
  };

  const submit = async () => {
    const clean = text.trim();
    if (!clean && attachments.length === 0 && !includeVision) return;

    const lower = clean.toLowerCase();
    if (lower === "/plan") {
      await setTrustMode("plan");
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/supervised") {
      await setTrustMode("supervised");
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/auto") {
      await setTrustMode("full_auto");
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower.startsWith("/trust ")) {
      const arg = lower.slice(7).trim();
      const mapped: TrustMode | null =
        arg === "plan" ? "plan" : arg === "supervised" ? "supervised" : arg === "auto" || arg === "full_auto" ? "full_auto" : null;
      if (mapped) {
        await setTrustMode(mapped);
        setText("");
        setSuggestions([]);
        return;
      }
    }
    if (lower === "/new") {
      await createThread("New Chat");
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/clear") {
      await clearThread(activeTid);
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/runs") {
      setNav("runs");
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/dnd") {
      await setDndMode(!runtime.dnd_mode);
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/screen") {
      setIncludeVision(true);
      setText("");
      setSuggestions([]);
      return;
    }
    if (lower === "/model") {
      setText("");
      setSuggestions([]);
      modelSelectRef.current?.focus();
      return;
    }
    if (lower === "/help") {
      setText("");
      setSuggestions([]);
      setHelpNotice(
        "Slash commands: /screen, /clear, /runs, /plan, /supervised, /auto, /trust, /model, /new, /dnd • Shortcuts: Ctrl+K (search), Ctrl+N (new thread), Esc (close)"
      );
      return;
    }

    const toSend = clean;
    const atts = [...attachments];
    const refs = [...contextRefs];
    const vis = includeVision;
    setText("");
    setAttachments([]);
    setContextRefs([]);
    setIncludeVision(false);
    setSuggestions([]);
    setUploadError(null);
    setHelpNotice(null);

    await sendMessage({ text: toSend, include_vision: vis, attachments: atts, context_refs: refs });
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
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
      if (e.key === "Tab") {
        e.preventDefault();
        applySuggestion(suggestions[activeSugIdx]?.insert || suggestions[0].insert);
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const chosen = suggestions[activeSugIdx] || suggestions[0];
        if (chosen) applySuggestion(chosen.insert);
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
      if (!isThreadBusy) {
        void submit();
      }
    }
  };

  const configuredProviders = models.filter((m) => m.configured);

  return (
    <div
      className="border-t border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-3 sm:px-4 md:px-8 py-3 shrink-0 relative"
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {isDragging && (
        <div className="absolute inset-2 z-30 rounded-2xl border-2 border-dashed border-[var(--accent)] bg-[var(--accent-soft)] backdrop-blur-sm flex items-center justify-center gap-2 text-xs font-semibold text-[var(--accent)] pointer-events-none">
          <Upload className="w-4 h-4" />
          Drop files or images to attach to this thread
        </div>
      )}

      <div className="max-w-3xl mx-auto relative">
        {suggestions.length > 0 && (
          <div
            role="listbox"
            aria-label="Autocomplete suggestions"
            className="absolute bottom-full left-0 right-0 mb-2 rounded-xl glass-panel shadow-xl overflow-hidden z-20 max-h-60 overflow-y-auto"
          >
            {suggestions.map((s, idx) => {
              const selected = idx === activeSugIdx;
              return (
                <button
                  key={idx}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onMouseEnter={() => setActiveSugIdx(idx)}
                  onClick={() => applySuggestion(s.insert)}
                  className={`w-full text-left px-3 py-2 text-xs border-b border-[var(--border-subtle)] last:border-b-0 transition ${
                    selected
                      ? "bg-[var(--accent-soft)] text-[var(--accent)] font-medium"
                      : "hover:bg-[var(--bg-hover)] text-[var(--text-primary)]"
                  }`}
                >
                  {s.label}
                </button>
              );
            })}
          </div>
        )}

        {helpNotice && (
          <div className="mb-2 px-3 py-2 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] flex items-center justify-between gap-2 text-xs text-[var(--text-secondary)]">
            <span>{helpNotice}</span>
            <button
              type="button"
              onClick={() => setHelpNotice(null)}
              aria-label="Dismiss help notice"
              className="p-0.5 rounded hover:bg-[var(--bg-hover)]"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {uploadError && (
          <div className="mb-2 px-3 py-2 rounded-xl bg-[var(--danger)]/15 border border-[var(--danger)]/35 flex items-center justify-between gap-2 text-xs text-[var(--danger)]">
            <span className="flex items-center gap-1.5">
              <AlertCircle className="w-3.5 h-3.5 shrink-0" />
              {uploadError}
            </span>
            <button
              type="button"
              onClick={() => setUploadError(null)}
              aria-label="Dismiss upload error"
              className="p-0.5 rounded hover:bg-black/10"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {(includeVision || attachments.length > 0 || contextRefs.length > 0 || uploadingCount > 0) && (
          <div className="flex flex-wrap items-center gap-1.5 mb-2">
            {includeVision && (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-medium bg-[var(--accent-soft)] border border-[var(--accent)]/40 text-[var(--accent)]">
                <Camera className="w-3 h-3" />
                <span>Screen Snapshot Armed</span>
                <button
                  type="button"
                  onClick={() => setIncludeVision(false)}
                  aria-label="Clear armed screen snapshot"
                  className="hover:opacity-75"
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            )}

            {contextRefs.map((r) => (
              <span
                key={r}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] bg-[var(--accent-soft)] text-[var(--accent)]"
              >
                <span className="max-w-[200px] truncate">{r}</span>
                <button
                  type="button"
                  onClick={() => setContextRefs((prev) => prev.filter((x) => x !== r))}
                  aria-label={`Remove context reference ${r}`}
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}

            {attachments.map((a, idx) => (
              <span
                key={a.id || idx}
                className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] bg-[var(--bg-panel)] border border-[var(--border-strong)] text-[var(--text-primary)]"
              >
                {a.kind === "image" && (a.preview_url || a.url || a.data_url) ? (
                  <img
                    src={a.preview_url || a.url || a.data_url}
                    alt={a.name}
                    className="w-4 h-4 rounded object-cover"
                  />
                ) : (
                  <FileText className="w-3 h-3 text-[var(--text-muted)]" />
                )}
                <span className="max-w-[160px] truncate">{a.name}</span>
                <button
                  type="button"
                  onClick={() => setAttachments((prev) => prev.filter((_, i) => i !== idx))}
                  aria-label={`Remove attachment ${a.name}`}
                >
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}

            {uploadingCount > 0 && (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-secondary)]">
                <Loader2 className="w-3 h-3 animate-spin text-[var(--accent)]" />
                Uploading {uploadingCount}...
              </span>
            )}
          </div>
        )}

        {(voiceState.state !== "idle" || voiceState.live_mode) && (
          <div className="mb-2 px-3 py-1.5 rounded-xl bg-[var(--accent-soft)] border border-[var(--accent)]/40 flex items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-2 min-w-0">
              {voiceState.state === "transcribing" ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin text-[var(--accent)] shrink-0" />
              ) : (
                <span
                  className={`w-2 h-2 rounded-full shrink-0 ${
                    voiceState.state === "recording"
                      ? "bg-[var(--danger)] animate-pulse"
                      : voiceState.state === "speaking"
                      ? "bg-[var(--accent)] animate-pulse"
                      : "bg-[var(--ok)] animate-pulse"
                  }`}
                />
              )}
              <span className="font-medium text-[var(--text-primary)] truncate">
                {voiceState.state === "recording"
                  ? "Recording — click mic to send"
                  : voiceState.state === "transcribing"
                  ? "Transcribing speech..."
                  : voiceState.state === "speaking"
                  ? "Kiri is speaking..."
                  : "Live Voice: Listening"}
              </span>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <div className="w-20 h-1.5 rounded-full bg-black/30 overflow-hidden">
                <div
                  className={`h-full transition-all duration-100 ${
                    voiceState.state === "recording" ? "bg-[var(--danger)]" : "bg-[var(--accent)]"
                  }`}
                  style={{ width: `${Math.max(6, Math.min(100, Math.round(voiceState.level * 100)))}%` }}
                />
              </div>
              {voiceState.state === "speaking" && (
                <button
                  type="button"
                  onClick={() => void api.voiceBargeIn()}
                  className="px-2 py-0.5 rounded-md bg-black/30 hover:bg-black/50 text-[var(--text-primary)] flex items-center gap-1"
                  title="Stop Kiri speaking"
                  aria-label="Stop Kiri speaking"
                >
                  <VolumeX className="w-3 h-3" /> Stop
                </button>
              )}
            </div>
          </div>
        )}

        <div className="rounded-2xl glass-card border border-[var(--border-strong)] focus-within:border-[var(--accent)] transition p-2.5">
          <textarea
            ref={textareaRef}
            value={text}
            onChange={(e) => void handleInputChange(e.target.value)}
            onKeyDown={onKeyDown}
            onPaste={handlePaste}
            rows={1}
            aria-label="Chat message input"
            placeholder="Ask Kiri anything... (@file, @window, @tab, / commands, Ctrl+V or drop files)"
            className="w-full bg-transparent resize-none outline-none text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] min-h-[44px] max-h-[200px] overflow-y-auto select-text"
          />

          <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-[var(--border-subtle)] mt-1">
            <div className="flex items-center gap-1.5 flex-wrap">
              <select
                ref={modelSelectRef}
                value={selectedProvider ? `${selectedProvider}::${selectedModel}` : ""}
                onChange={(e) => {
                  if (!e.target.value) {
                    setModelSelection("", "");
                    return;
                  }
                  const [prov, mod] = e.target.value.split("::");
                  setModelSelection(prov, mod);
                }}
                className="text-[11px] px-2 py-1 rounded-lg bg-[var(--select-bg)] border border-[var(--border-subtle)] text-[var(--select-text)] outline-none"
                title="Model Override"
                aria-label="Model Override"
              >
                <option value="">Auto Router</option>
                {configuredProviders.map((p) => {
                  const opts =
                    p.model_options && p.model_options.length > 0
                      ? p.model_options
                      : p.models.map((m) => ({ id: m, label: m }));
                  return opts.map((m) => (
                    <option key={`${p.id}::${m.id}`} value={`${p.id}::${m.id}`}>
                      {m.label}
                    </option>
                  ));
                })}
              </select>

              <select
                value={selectedEffort}
                onChange={(e) => setEffortSelection(e.target.value)}
                className="text-[11px] px-2 py-1 rounded-lg bg-[var(--select-bg)] border border-[var(--border-subtle)] text-[var(--select-text)] outline-none"
                title="Reasoning Effort"
                aria-label="Reasoning Effort"
              >
                <option value="auto">Effort: Auto</option>
                <option value="none">Effort: Instant</option>
                <option value="low">Effort: Low</option>
                <option value="medium">Effort: Medium</option>
                <option value="high">Effort: High</option>
              </select>

              <button
                type="button"
                onClick={() => setIncludeVision((v) => !v)}
                aria-pressed={includeVision}
                aria-label="Include Live Screen Snapshot"
                className={`p-1.5 rounded-lg text-xs transition ${
                  includeVision
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                }`}
                title="Include Live Screen Snapshot (/screen)"
              >
                <Camera className="w-4 h-4" />
              </button>

              <label
                className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)] cursor-pointer"
                title="Attach File or Image"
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
                    if (files.length > 0) {
                      void uploadFiles(files);
                    }
                  }}
                />
              </label>

              <button
                type="button"
                onClick={() => void api.voicePtt(voiceState.state !== "recording")}
                aria-label={
                  voiceState.state === "recording" ? "Stop Recording & Send" : "Push-to-Talk Voice Input"
                }
                className={`p-1.5 rounded-lg transition ${
                  voiceState.state === "recording"
                    ? "bg-[var(--danger)]/20 text-[var(--danger)] animate-pulse"
                    : voiceState.state === "transcribing"
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                }`}
                title={voiceState.state === "recording" ? "Stop Recording & Send" : "Push-to-Talk (Ctrl+Alt+V)"}
              >
                {voiceState.state === "recording" ? (
                  <Square className="w-4 h-4 fill-current" />
                ) : voiceState.state === "transcribing" ? (
                  <Loader2 className="w-4 h-4 animate-spin" />
                ) : (
                  <Mic className="w-4 h-4" />
                )}
              </button>

              <button
                type="button"
                onClick={() => void api.voiceLive(!voiceState.live_mode)}
                aria-pressed={voiceState.live_mode}
                aria-label="Toggle Hands-Free Live Voice Mode"
                className={`p-1.5 rounded-lg transition ${
                  voiceState.live_mode
                    ? "bg-[var(--ok)]/20 text-[var(--ok)]"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                }`}
                title="Toggle Hands-Free Live Voice Mode"
              >
                <Radio className="w-4 h-4" />
              </button>
            </div>

            {isThreadBusy ? (
              <button
                type="button"
                onClick={() => void cancelChat(activeTid)}
                aria-label="Stop generating response"
                className="px-3.5 py-1.5 rounded-xl bg-[var(--danger)] text-white text-xs font-semibold flex items-center gap-1.5 hover:opacity-90 transition"
              >
                <Square className="w-3.5 h-3.5 fill-current" />
                Stop
              </button>
            ) : (
              <button
                type="button"
                disabled={uploadingCount > 0}
                onClick={() => void submit()}
                aria-label="Send message"
                className="px-3.5 py-1.5 rounded-xl bg-[var(--accent)] text-white text-xs font-semibold flex items-center gap-1.5 hover:opacity-90 disabled:opacity-50 transition"
              >
                <Send className="w-3.5 h-3.5" />
                Send
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
