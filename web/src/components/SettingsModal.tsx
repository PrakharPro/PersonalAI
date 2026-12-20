import { useEffect, useState } from "react";
import { Check, Cpu, Mic, Palette, Smartphone, Sparkles, X } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { SettingsTab, ThemeId } from "../types";
import { RemoteBridgeTab } from "./RemoteBridgeTab";

const CORE_PERSONALITIES = ["normal", "warm", "concise", "energetic", "sweet", "angry", "scary", "yandere", "dangerous"];
const OUTFITS = ["casual", "office", "home", "school", "maid", "furry"];
const RESPONSE_LENGTHS = ["concise", "natural", "detailed"];
const INTENSITIES = ["subtle", "standard", "full", "maximum"];

export function SettingsModal() {
  const open = useWorkbenchStore((s) => s.settingsModalOpen);
  const tab = useWorkbenchStore((s) => s.settingsTab);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const close = useWorkbenchStore((s) => s.closeSettingsModal);
  const theme = useWorkbenchStore((s) => s.theme);
  const setTheme = useWorkbenchStore((s) => s.setTheme);
  const runtime = useWorkbenchStore((s) => s.runtime);
  const models = useWorkbenchStore((s) => s.models);
  const personaSettings = useWorkbenchStore((s) => s.personaSettings);
  const bootstrap = useWorkbenchStore((s) => s.bootstrap);
  const setDndMode = useWorkbenchStore((s) => s.setDndMode);
  const setOverlayCompact = useWorkbenchStore((s) => s.setOverlayCompact);

  const [assistantName, setAssistantName] = useState("Kiri");
  const [userName, setUserName] = useState("");
  const [userHonorific, setUserHonorific] = useState("auto");
  const [personality, setPersonality] = useState(runtime.personality);
  const [outfit, setOutfit] = useState(runtime.outfit);
  const [personaIntensity, setPersonaIntensity] = useState("full");
  const [outfitStrength, setOutfitStrength] = useState("off");
  const [responseLength, setResponseLength] = useState("natural");
  const [proactivity, setProactivity] = useState(0.5);
  const [customInstructions, setCustomInstructions] = useState("");
  const [voiceEnabled, setVoiceEnabled] = useState(false);
  const [voiceHotkey, setVoiceHotkey] = useState("ctrl+alt+v");
  const [voiceRate, setVoiceRate] = useState(0);
  const [voicePitch, setVoicePitch] = useState(0);
  const [privacyMode, setPrivacyMode] = useState(runtime.privacy_mode);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    if (!open) return;
    setAssistantName(String(personaSettings.assistant_name || "Kiri"));
    setUserName(String(personaSettings.user_name || ""));
    setUserHonorific(String(personaSettings.user_honorific || "auto"));
    setPersonality(runtime.personality || "normal");
    setOutfit(runtime.outfit || "casual");
    setPersonaIntensity(String(personaSettings.persona_intensity || "full"));
    setOutfitStrength(String(personaSettings.outfit_roleplay_strength || "off"));
    setResponseLength(String(personaSettings.response_length || "natural"));
    setProactivity(typeof personaSettings.proactivity_level === "number" ? personaSettings.proactivity_level : 0.5);
    setCustomInstructions(String(personaSettings.custom_instructions || ""));
    setVoiceEnabled(Boolean(personaSettings.voice_enabled));
    setVoiceHotkey(String(personaSettings.voice_hotkey || "ctrl+alt+v"));
    setVoiceRate(Number(personaSettings.voice_rate || 0));
    setVoicePitch(Number(personaSettings.voice_pitch || 0));
    setPrivacyMode(Boolean(runtime.privacy_mode));
  }, [open, personaSettings, runtime]);

  if (!open) return null;

  const saveAll = async () => {
    setSaving(true);
    try {
      await api.updateSettings({
        personality,
        outfit,
        privacy_mode: privacyMode,
        persona_settings: {
          assistant_name: assistantName.trim() || "Kiri",
          user_name: userName.trim(),
          user_honorific: userHonorific.trim() || "auto",
          persona_intensity: personaIntensity,
          outfit_roleplay_strength: outfitStrength,
          response_length: responseLength,
          proactivity_level: proactivity,
          custom_instructions: customInstructions,
          voice_enabled: voiceEnabled,
          voice_hotkey: voiceHotkey.trim() || "ctrl+alt+v",
          voice_rate: voiceRate,
          voice_pitch: voicePitch,
        },
      });
      await bootstrap();
      setSaved(true);
      window.setTimeout(() => setSaved(false), 1600);
    } finally {
      setSaving(false);
    }
  };

  const tabs: Array<{ id: SettingsTab; label: string; icon: typeof Palette }> = [
    { id: "general", label: "General & Theme", icon: Palette },
    { id: "providers", label: "Models & Providers", icon: Cpu },
    { id: "voice", label: "Voice & Audio", icon: Mic },
    { id: "companion", label: "Companion & Persona", icon: Sparkles },
    { id: "remote", label: "Remote & Mobile", icon: Smartphone },
  ];

  return (
    <div
      className="fixed inset-0 z-50 bg-black/65 backdrop-blur-xs flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Settings and Studio"
      onClick={close}
    >
      <div
        className="w-full max-w-3xl h-[min(620px,85vh)] rounded-2xl glass-modal flex overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Sidebar Tabs */}
        <div className="w-52 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] p-3 flex flex-col gap-1">
          <div className="px-2 pb-2 text-xs font-semibold text-[var(--text-primary)]">
            Settings &amp; Studio
          </div>
          {tabs.map((t) => {
            const Icon = t.icon;
            const active = tab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => openSettingsModal(t.id)}
                className={`w-full px-2.5 py-2 rounded-lg text-xs font-medium flex items-center gap-2 transition ${
                  active
                    ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5 shrink-0" />
                {t.label}
              </button>
            );
          })}
          <div className="mt-auto pt-3 border-t border-[var(--border-subtle)] px-2 space-y-1 text-[10.5px] text-[var(--text-muted)] font-mono">
            <div>Ctrl+K • Command Palette</div>
            <div>Ctrl+\\ • Toggle Canvas</div>
            <div>Shift+Tab • Cycle Mode</div>
            <div>Ctrl+Alt+Space • Spotlight</div>
          </div>
        </div>

        {/* Content Pane */}
        <div className="flex-1 flex flex-col min-w-0">
          <div className="h-12 px-5 border-b border-[var(--border-subtle)] flex items-center justify-between shrink-0">
            <h2 className="text-sm font-semibold">{tabs.find((t) => t.id === tab)?.label}</h2>
            <button
              type="button"
              onClick={close}
              aria-label="Close Settings"
              className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
            {tab === "general" && (
              <>
                <div className="space-y-2">
                  <div className="font-semibold text-[var(--text-primary)]">Appearance Theme</div>
                  <div className="grid grid-cols-3 gap-2.5">
                    {(
                      [
                        { id: "obsidian", name: "Obsidian", desc: "Deep neutral dark", swatch: "#090a0f" },
                        { id: "midnight", name: "Midnight", desc: "Slate blue dark", swatch: "#060a13" },
                        { id: "daylight", name: "Daylight", desc: "Crisp high-contrast", swatch: "#f8f9fc" },
                      ] as Array<{ id: ThemeId; name: string; desc: string; swatch: string }>
                    ).map((opt) => {
                      const active = theme === opt.id;
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => setTheme(opt.id)}
                          className={`p-3 rounded-xl border text-left transition ${
                            active
                              ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                              : "border-[var(--border-subtle)] bg-[var(--bg-panel)] hover:border-[var(--border-strong)]"
                          }`}
                        >
                          <div className="flex items-center justify-between mb-2">
                            <span
                              className="w-5 h-5 rounded-full border border-white/20"
                              style={{ background: opt.swatch }}
                            />
                            {active && <Check className="w-3.5 h-3.5 text-[var(--accent)]" />}
                          </div>
                          <div className="font-semibold text-[var(--text-primary)]">{opt.name}</div>
                          <div className="text-[10.5px] text-[var(--text-muted)]">{opt.desc}</div>
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div className="space-y-2.5 pt-2 border-t border-[var(--border-subtle)]">
                  <div className="font-semibold text-[var(--text-primary)]">Workspace &amp; Presence</div>
                  <label className="flex items-center justify-between p-3 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] cursor-pointer">
                    <div>
                      <div className="font-medium text-[var(--text-primary)]">Do Not Disturb</div>
                      <div className="text-[11px] text-[var(--text-muted)]">Silence proactive bubbles and chimes</div>
                    </div>
                    <input
                      type="checkbox"
                      checked={runtime.dnd_mode}
                      onChange={(e) => void setDndMode(e.target.checked)}
                      className="accent-[var(--accent)] w-4 h-4"
                    />
                  </label>
                  <label className="flex items-center justify-between p-3 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] cursor-pointer">
                    <div>
                      <div className="font-medium text-[var(--text-primary)]">Compact Overlay Pill (HUD)</div>
                      <div className="text-[11px] text-[var(--text-muted)]">Toggle Dynamic-Island companion mode (Ctrl+Alt+M)</div>
                    </div>
                    <input
                      type="checkbox"
                      checked={runtime.compact_overlay_mode}
                      onChange={(e) => void setOverlayCompact(e.target.checked)}
                      className="accent-[var(--accent)] w-4 h-4"
                    />
                  </label>
                  <label className="flex items-center justify-between p-3 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] cursor-pointer">
                    <div>
                      <div className="font-medium text-[var(--text-primary)]">Privacy Mode</div>
                      <div className="text-[11px] text-[var(--text-muted)]">Pause automatic ambient sensing telemetry</div>
                    </div>
                    <input
                      type="checkbox"
                      checked={privacyMode}
                      onChange={(e) => setPrivacyMode(e.target.checked)}
                      className="accent-[var(--accent)] w-4 h-4"
                    />
                  </label>
                </div>
              </>
            )}

            {tab === "providers" && (
              <div className="space-y-2.5">
                <p className="text-[var(--text-secondary)]">
                  Provider API keys are loaded from your local <code className="font-mono">.env</code> file. Use the
                  Composer model switcher (<code className="font-mono">Ctrl+K</code>) to route per message.
                </p>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                  {models.map((m) => (
                    <div
                      key={m.id}
                      className="p-3 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] space-y-1.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-[var(--text-primary)]">{m.label}</span>
                        <span
                          className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                            m.configured
                              ? "bg-[var(--ok)]/15 text-[var(--ok)]"
                              : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                          }`}
                        >
                          {m.configured ? "Ready" : "No Key"}
                        </span>
                      </div>
                      <div className="text-[10.5px] font-mono text-[var(--text-muted)] truncate">
                        {m.base_url || m.protocol}
                      </div>
                      <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">
                        {m.model_options?.length
                          ? m.model_options.map((o) => o.label).join(", ")
                          : m.models.join(", ") || "Custom"}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {tab === "voice" && (
              <div className="space-y-4">
                <label className="flex items-center justify-between p-3 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] cursor-pointer">
                  <div>
                    <div className="font-medium text-[var(--text-primary)]">Enable Streaming Neural Voice</div>
                    <div className="text-[11px] text-[var(--text-muted)]">
                      In-memory edge-tts synthesis with code-block skipping and instant barge-in
                    </div>
                  </div>
                  <input
                    type="checkbox"
                    checked={voiceEnabled}
                    onChange={(e) => setVoiceEnabled(e.target.checked)}
                    className="accent-[var(--accent)] w-4 h-4"
                  />
                </label>

                <label className="block space-y-1.5">
                  <span className="font-medium text-[var(--text-secondary)]">Push-to-Talk Hotkey</span>
                  <input
                    value={voiceHotkey}
                    onChange={(e) => setVoiceHotkey(e.target.value)}
                    className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
                  />
                </label>

                <div className="grid grid-cols-2 gap-4">
                  <label className="block space-y-1.5">
                    <span className="font-medium text-[var(--text-secondary)]">
                      Speech Rate ({voiceRate >= 0 ? `+${voiceRate}` : voiceRate}%)
                    </span>
                    <input
                      type="range"
                      min={-40}
                      max={40}
                      value={voiceRate}
                      onChange={(e) => setVoiceRate(Number(e.target.value))}
                      className="w-full accent-[var(--accent)]"
                    />
                  </label>
                  <label className="block space-y-1.5">
                    <span className="font-medium text-[var(--text-secondary)]">
                      Pitch ({voicePitch >= 0 ? `+${voicePitch}` : voicePitch} Hz)
                    </span>
                    <input
                      type="range"
                      min={-15}
                      max={15}
                      value={voicePitch}
                      onChange={(e) => setVoicePitch(Number(e.target.value))}
                      className="w-full accent-[var(--accent)]"
                    />
                  </label>
                </div>
              </div>
            )}

            {tab === "companion" && (
              <div className="space-y-4">
                <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Assistant Name</span>
                    <input
                      value={assistantName}
                      onChange={(e) => setAssistantName(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                    />
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Your Name</span>
                    <input
                      value={userName}
                      onChange={(e) => setUserName(e.target.value)}
                      placeholder="Optional"
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                    />
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Honorific</span>
                    <input
                      value={userHonorific}
                      onChange={(e) => setUserHonorific(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                    />
                  </label>
                </div>

                <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Personality</span>
                    <select
                      value={personality}
                      onChange={(e) => setPersonality(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
                    >
                      {CORE_PERSONALITIES.map((p) => (
                        <option key={p} value={p}>{p}</option>
                      ))}
                    </select>
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Response Style</span>
                    <select
                      value={responseLength}
                      onChange={(e) => setResponseLength(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
                    >
                      {RESPONSE_LENGTHS.map((l) => (
                        <option key={l} value={l}>{l}</option>
                      ))}
                    </select>
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Desktop Outfit</span>
                    <select
                      value={outfit}
                      onChange={(e) => setOutfit(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
                    >
                      {OUTFITS.map((o) => (
                        <option key={o} value={o}>{o}</option>
                      ))}
                    </select>
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Persona Intensity</span>
                    <select
                      value={personaIntensity}
                      onChange={(e) => setPersonaIntensity(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
                    >
                      {INTENSITIES.map((i) => (
                        <option key={i} value={i}>{i}</option>
                      ))}
                    </select>
                  </label>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">Outfit Roleplay Strength</span>
                    <select
                      value={outfitStrength}
                      onChange={(e) => setOutfitStrength(e.target.value)}
                      className="w-full px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
                    >
                      <option value="off">Off (Recommended)</option>
                      <option value="subtle">Subtle</option>
                      <option value="full">Full</option>
                    </select>
                  </label>
                  <label className="space-y-1 block">
                    <span className="text-[var(--text-secondary)]">
                      Proactivity Level ({Math.round(proactivity * 100)}%)
                    </span>
                    <input
                      type="range"
                      min={0}
                      max={1}
                      step={0.05}
                      value={proactivity}
                      onChange={(e) => setProactivity(Number(e.target.value))}
                      className="w-full accent-[var(--accent)] mt-2"
                    />
                  </label>
                </div>

                <label className="space-y-1 block">
                  <span className="text-[var(--text-secondary)]">Custom System Instructions</span>
                  <textarea
                    value={customInstructions}
                    onChange={(e) => setCustomInstructions(e.target.value)}
                    rows={4}
                    placeholder="Add persistent style preferences, coding conventions, or domain instructions..."
                    className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                  />
                </label>
              </div>
            )}

            {tab === "remote" && <RemoteBridgeTab />}
          </div>

          <div className="h-14 px-5 border-t border-[var(--border-subtle)] flex items-center justify-end gap-2 shrink-0 bg-[var(--bg-elevated)]">
            <button
              type="button"
              onClick={close}
              className="px-3.5 py-1.5 rounded-lg text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
            >
              Close
            </button>
            <button
              type="button"
              disabled={saving}
              onClick={() => void saveAll()}
              className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center gap-1.5 hover:opacity-90 disabled:opacity-50"
            >
              {saved && <Check className="w-3.5 h-3.5" />}
              {saved ? "Saved" : saving ? "Saving..." : "Save Changes"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
