import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

const PERSONALITIES = ["normal", "sweet", "energetic", "boring", "angry", "scary", "yandere", "dangerous"];
const OUTFITS = ["casual", "office", "maid", "school", "home", "furry"];

export function StudioView() {
  const { runtime, models, personaSettings, bootstrap } = useWorkbenchStore();
  const [personality, setPersonality] = useState(runtime.personality);
  const [outfit, setOutfit] = useState(runtime.outfit);
  const [voiceEnabled, setVoiceEnabled] = useState(Boolean(personaSettings.voice_enabled));
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setPersonality(runtime.personality);
    setOutfit(runtime.outfit);
    setVoiceEnabled(Boolean(personaSettings.voice_enabled));
  }, [runtime.personality, runtime.outfit, personaSettings.voice_enabled]);

  const save = async () => {
    await api.updateSettings({
      personality,
      outfit,
      persona_settings: { voice_enabled: voiceEnabled },
    });
    await bootstrap();
    setSaved(true);
    window.setTimeout(() => setSaved(false), 1500);
  };

  return (
    <div className="flex-1 overflow-y-auto p-4 md:p-6 space-y-6 max-w-3xl select-text">
      <div>
        <h2 className="text-lg font-semibold">Persona, Outfit, Voice &amp; Provider Studio</h2>
        <p className="text-xs text-[var(--text-secondary)]">
          Customize Kiri&apos;s personality, desktop outfit, neural voice, and connected LLM providers.
        </p>
      </div>

      <div className="p-4 rounded-xl glass-card space-y-4 text-xs">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <label className="space-y-1.5 block">
            <span className="font-medium text-[var(--text-secondary)]">Personality</span>
            <select
              value={personality}
              onChange={(e) => setPersonality(e.target.value)}
              className="w-full px-3 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
            >
              {PERSONALITIES.map((p) => (
                <option key={p} value={p} className="bg-[var(--select-bg)] text-[var(--select-text)]">
                  {p}
                </option>
              ))}
            </select>
          </label>

          <label className="space-y-1.5 block">
            <span className="font-medium text-[var(--text-secondary)]">Desktop Outfit</span>
            <select
              value={outfit}
              onChange={(e) => setOutfit(e.target.value)}
              className="w-full px-3 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
            >
              {OUTFITS.map((o) => (
                <option key={o} value={o} className="bg-[var(--select-bg)] text-[var(--select-text)]">
                  {o}
                </option>
              ))}
            </select>
          </label>
        </div>

        <label className="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            checked={voiceEnabled}
            onChange={(e) => setVoiceEnabled(e.target.checked)}
            className="accent-[var(--accent)]"
          />
          <span>Enable Streaming Neural Voice (edge-tts with code-block skipping &amp; barge-in)</span>
        </label>

        <button
          type="button"
          onClick={() => void save()}
          className="px-4 py-2 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 hover:opacity-90 transition"
        >
          {saved && <Check className="w-3.5 h-3.5" />}
          {saved ? "Saved!" : "Save Studio Settings"}
        </button>
      </div>

      <div className="p-4 rounded-xl glass-card space-y-3 text-xs">
        <h3 className="font-semibold text-sm">Connected LLM Providers</h3>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
          {models.map((m) => (
            <div
              key={m.id}
              className="p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between gap-2"
            >
              <div className="min-w-0">
                <div className="font-semibold">{m.label}</div>
                <div className="text-[10px] text-[var(--text-muted)] truncate">
                  {m.model_options && m.model_options.length > 0
                    ? m.model_options.map((o) => o.label).join(", ")
                    : m.models.join(", ") || "Custom"}
                </div>
              </div>
              <span
                className={`px-2 py-0.5 rounded-full text-[10px] font-medium shrink-0 ${
                  m.configured
                    ? "bg-[var(--ok)]/20 text-[var(--ok)]"
                    : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                }`}
              >
                {m.configured ? "Ready" : "No Key"}
              </span>
            </div>
          ))}
        </div>
      </div>

      <div className="p-4 rounded-xl glass-card space-y-1.5 text-xs text-[var(--text-secondary)]">
        <h3 className="font-semibold text-sm text-[var(--text-primary)]">Shortcuts</h3>
        <div>
          <code>Ctrl+K</code> / <code>Cmd+K</code> — Focus thread search
        </div>
        <div>
          <code>Ctrl+N</code> / <code>Cmd+N</code> — Create a new chat thread
        </div>
        <div>
          <code>Esc</code> — Close drawers / overlays
        </div>
        <div>
          <code>Ctrl+Alt+C</code> — Open / Focus Kiri Workbench
        </div>
        <div>
          <code>Ctrl+Alt+Space</code> — Raycast-Style Spotlight Command Bar
        </div>
        <div>
          <code>Ctrl+Alt+M</code> — Toggle Compact Dynamic-Island / Orb Mode
        </div>
        <div>
          <code>Ctrl+Alt+V</code> — Push-to-Talk Voice Input
        </div>
      </div>
    </div>
  );
}
