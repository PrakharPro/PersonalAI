import { useState, type ClipboardEvent, type KeyboardEvent } from "react";
import {
  Camera,
  Mic,
  Paperclip,
  Radio,
  Send,
  X,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import { wsClient } from "../ws";

const SLASH_COMMANDS = [
  { cmd: "/plan", desc: "Switch to Plan (read-only) mode" },
  { cmd: "/supervised", desc: "Switch to Supervised approval mode" },
  { cmd: "/auto", desc: "Switch to Full Auto mode" },
  { cmd: "/new", desc: "Create a new chat thread" },
  { cmd: "/dnd", desc: "Toggle Do Not Disturb" },
  { cmd: "/screen", desc: "Include live screen snapshot" },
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
    setTrustMode,
    setDndMode,
    createThread,
    runtime,
    voiceState,
  } = useWorkbenchStore();

  const [text, setText] = useState("");
  const [includeVision, setIncludeVision] = useState(false);
  const [attachments, setAttachments] = useState<Array<{ kind: string; name: string; data_url?: string }>>([]);
  const [contextRefs, setContextRefs] = useState<string[]>([]);
  const [suggestions, setSuggestions] = useState<Array<{ label: string; insert: string }>>([]);

  const handleInputChange = async (val: string) => {
    setText(val);
    const trimmed = val.trimStart();
    if (trimmed.startsWith("/") && !trimmed.includes(" ")) {
      setSuggestions(
        SLASH_COMMANDS.filter((c) => c.cmd.startsWith(trimmed.toLowerCase())).map((c) => ({
          label: `${c.cmd} — ${c.desc}`,
          insert: c.cmd,
        }))
      );
      return;
    }
    const atMatch = /@(file|window|tab)(?::([^\s]*))?$/i.exec(val);
    if (atMatch) {
      const kind = atMatch[1].toLowerCase();
      const q = atMatch[2] || "";
      try {
        if (kind === "window") {
          const res = await api.contextWindows();
          setSuggestions(
            res.windows.slice(0, 6).map((w) => ({
              label: `Window: ${w.process} — ${w.title}`,
              insert: `@window:${w.process}|${w.title}`,
            }))
          );
          return;
        }
        if (kind === "tab") {
          const res = await api.contextTabs();
          setSuggestions(
            res.tabs.slice(0, 6).map((t) => ({
              label: `Tab: ${t.title || t.url || "untitled"}`,
              insert: `@tab:${t.url || t.title || ""}`,
            }))
          );
          return;
        }
        if (kind === "file") {
          const res = await api.contextFiles(runtime.active_workspace_path, q);
          setSuggestions(
            res.files.slice(0, 8).map((f) => ({
              label: `${f.is_dir ? "📁" : "📄"} ${f.name}`,
              insert: `@file:${f.path}`,
            }))
          );
          return;
        }
      } catch {
        // ignore autocomplete errors
      }
    }
    setSuggestions([]);
  };

  const applySuggestion = (insert: string) => {
    if (insert.startsWith("/")) {
      setText(insert);
      setSuggestions([]);
      return;
    }
    setContextRefs((prev) => (prev.includes(insert) ? prev : [...prev, insert]));
    setText((prev) => prev.replace(/@(file|window|tab)(?::[^\s]*)?$/i, "").trimEnd() + " ");
    setSuggestions([]);
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    for (const item of Array.from(items)) {
      if (item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (!file) continue;
        const reader = new FileReader();
        reader.onload = () => {
          setAttachments((prev) => [
            ...prev,
            { kind: "image", name: file.name || "pasted-image.png", data_url: String(reader.result || "") },
          ]);
        };
        reader.readAsDataURL(file);
      }
    }
  };

  const submit = async () => {
    const clean = text.trim();
    if (!clean && attachments.length === 0) return;

    if (clean === "/plan") {
      await setTrustMode("plan");
      setText("");
      return;
    }
    if (clean === "/supervised") {
      await setTrustMode("supervised");
      setText("");
      return;
    }
    if (clean === "/auto") {
      await setTrustMode("full_auto");
      setText("");
      return;
    }
    if (clean === "/new") {
      await createThread("New Chat");
      setText("");
      return;
    }
    if (clean === "/dnd") {
      await setDndMode(!runtime.dnd_mode);
      setText("");
      return;
    }
    if (clean === "/screen") {
      setIncludeVision(true);
      setText("");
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

    await sendMessage({ text: toSend, include_vision: vis, attachments: atts, context_refs: refs });
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  const configuredProviders = models.filter((m) => m.configured);

  return (
    <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-4 md:px-8 py-3 shrink-0">
      <div className="max-w-3xl mx-auto relative">
        {suggestions.length > 0 && (
          <div className="absolute bottom-full left-0 right-0 mb-2 rounded-xl glass-panel shadow-xl overflow-hidden z-20 max-h-56 overflow-y-auto">
            {suggestions.map((s, idx) => (
              <button
                key={idx}
                onClick={() => applySuggestion(s.insert)}
                className="w-full text-left px-3 py-2 text-xs hover:bg-[var(--bg-hover)] text-[var(--text-primary)] border-b border-[var(--border-subtle)] last:border-b-0"
              >
                {s.label}
              </button>
            ))}
          </div>
        )}

        {(attachments.length > 0 || contextRefs.length > 0) && (
          <div className="flex flex-wrap gap-1.5 mb-2">
            {contextRefs.map((r) => (
              <span
                key={r}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] bg-[var(--accent-soft)] text-[var(--accent)]"
              >
                <span className="max-w-[200px] truncate">{r}</span>
                <button onClick={() => setContextRefs((prev) => prev.filter((x) => x !== r))}>
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
            {attachments.map((a, idx) => (
              <span
                key={idx}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] bg-[var(--bg-panel)] border border-[var(--border-strong)]"
              >
                <span>{a.name}</span>
                <button onClick={() => setAttachments((prev) => prev.filter((_, i) => i !== idx))}>
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
          </div>
        )}

        <div className="rounded-2xl glass-card border border-[var(--border-strong)] focus-within:border-[var(--accent)] transition p-2.5">
          <textarea
            value={text}
            onChange={(e) => void handleInputChange(e.target.value)}
            onKeyDown={onKeyDown}
            onPaste={handlePaste}
            rows={2}
            placeholder="Ask Kiri anything... (@file, @window, @tab, / commands, Ctrl+V image)"
            className="w-full bg-transparent resize-none outline-none text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] max-h-40 select-text"
          />

          <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-[var(--border-subtle)] mt-1">
            <div className="flex items-center gap-1.5 flex-wrap">
              <select
                value={selectedProvider ? `${selectedProvider}::${selectedModel}` : ""}
                onChange={(e) => {
                  if (!e.target.value) {
                    setModelSelection("", "");
                    return;
                  }
                  const [prov, mod] = e.target.value.split("::");
                  setModelSelection(prov, mod);
                }}
                className="text-[11px] px-2 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[var(--text-secondary)] outline-none"
                title="Model Override"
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
                className="text-[11px] px-2 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[var(--text-secondary)] outline-none"
                title="Reasoning Effort"
              >
                <option value="auto">Effort: Auto</option>
                <option value="none">Effort: Instant</option>
                <option value="low">Effort: Low</option>
                <option value="medium">Effort: Medium</option>
                <option value="high">Effort: High</option>
              </select>

              <button
                onClick={() => setIncludeVision((v) => !v)}
                className={`p-1.5 rounded-lg text-xs transition ${
                  includeVision
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                }`}
                title="Include Live Screen Snapshot"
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
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (!f) return;
                    const reader = new FileReader();
                    reader.onload = () => {
                      setAttachments((prev) => [
                        ...prev,
                        {
                          kind: f.type.startsWith("image/") ? "image" : "file",
                          name: f.name,
                          data_url: String(reader.result || ""),
                        },
                      ]);
                    };
                    reader.readAsDataURL(f);
                  }}
                />
              </label>

              <button
                onClick={() => wsClient.send({ type: "voice_ptt", active: true })}
                className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                title="Push-to-Talk (Ctrl+Alt+V)"
              >
                <Mic className="w-4 h-4" />
              </button>

              <button
                onClick={() => wsClient.send({ type: "voice_live_set", enabled: !voiceState.live_mode })}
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

            <button
              onClick={() => void submit()}
              className="px-3.5 py-1.5 rounded-xl bg-[var(--accent)] text-white text-xs font-semibold flex items-center gap-1.5 hover:opacity-90 transition"
            >
              <Send className="w-3.5 h-3.5" />
              Send
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
