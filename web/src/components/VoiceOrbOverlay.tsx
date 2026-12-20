import { useEffect, useRef } from "react";
import { Mic, MicOff, Radio, Square, Volume2, X } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

export function VoiceOrbOverlay() {
  const open = useWorkbenchStore((s) => s.voiceOrbOpen);
  const setOpen = useWorkbenchStore((s) => s.setVoiceOrbOpen);
  const voiceState = useWorkbenchStore((s) => s.voiceState);
  const voiceTranscript = useWorkbenchStore((s) => s.voiceTranscript);
  const voicePresets = useWorkbenchStore((s) => s.voicePresets);
  const selectedPreset = useWorkbenchStore((s) => s.selectedVoicePreset);
  const setSelectedPreset = useWorkbenchStore((s) => s.setSelectedVoicePreset);
  const refreshVoicePresets = useWorkbenchStore((s) => s.refreshVoicePresets);

  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    if (!open) return;
    if (voicePresets.length === 0) {
      void refreshVoicePresets();
    }
  }, [open, voicePresets.length, refreshVoicePresets]);

  useEffect(() => {
    if (!open) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let raf = 0;
    let t = 0;
    const draw = () => {
      t += 0.035;
      const w = canvas.width;
      const h = canvas.height;
      const cx = w / 2;
      const cy = h / 2;
      ctx.clearRect(0, 0, w, h);

      const st = useWorkbenchStore.getState().voiceState;
      const mode = String(st.state || "idle").toLowerCase();
      const lvl = Math.max(0.08, Math.min(1, Number(st.level || 0) + (mode === "listening" || mode === "speaking" ? 0.32 : 0.05)));

      const primary =
        mode === "listening"
          ? [239, 68, 68]
          : mode === "speaking"
          ? [56, 189, 248]
          : mode === "thinking"
          ? [245, 158, 11]
          : [124, 108, 255];

      // Concentric audio-reactive rings
      for (let i = 3; i >= 1; i -= 1) {
        const pulse = Math.sin(t * (1.4 + i * 0.35) + i) * 7 * lvl;
        const r = 46 + i * 20 + pulse + lvl * 14;
        ctx.beginPath();
        ctx.arc(cx, cy, r, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(${primary[0]}, ${primary[1]}, ${primary[2]}, ${(0.28 / i).toFixed(3)})`;
        ctx.lineWidth = 2;
        ctx.stroke();
      }

      // Glowing fluid core
      const coreR = 48 + Math.sin(t * 2.2) * 4 * lvl + lvl * 8;
      const grad = ctx.createRadialGradient(cx - 12, cy - 12, 8, cx, cy, coreR * 1.25);
      grad.addColorStop(0, `rgba(255, 255, 255, 0.92)`);
      grad.addColorStop(0.42, `rgba(${primary[0]}, ${primary[1]}, ${primary[2]}, 0.95)`);
      grad.addColorStop(1, `rgba(${primary[0]}, ${primary[1]}, ${primary[2]}, 0.08)`);
      ctx.beginPath();
      ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
      ctx.fillStyle = grad;
      ctx.fill();

      raf = window.requestAnimationFrame(draw);
    };

    raf = window.requestAnimationFrame(draw);
    return () => window.cancelAnimationFrame(raf);
  }, [open]);

  if (!open) return null;

  const isListening = voiceState.state === "listening";
  const isSpeaking = voiceState.state === "speaking";

  const applyPreset = async (presetId: string) => {
    setSelectedPreset(presetId);
    const found = voicePresets.find((p) => p.id === presetId);
    if (found) {
      await api
        .updateSettings({
          persona_settings: {
            voice_preset: found.id,
            ...(found.voice ? { tts_voice: found.voice } : {}),
          },
        })
        .catch(() => {});
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Voice Orb HUD"
      onClick={() => setOpen(false)}
    >
      <div
        className="w-full max-w-md rounded-3xl glass-modal p-6 flex flex-col items-center gap-4 text-center"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="w-full flex items-center justify-between">
          <div className="inline-flex items-center gap-1.5 text-xs font-semibold text-[var(--text-primary)]">
            <Volume2 className="w-4 h-4 text-[var(--accent)]" />
            Kiri Voice Orb
          </div>
          <div className="flex items-center gap-2">
            <span className="px-2 py-0.5 rounded-full text-[10.5px] font-mono uppercase bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-secondary)]">
              {voiceState.state || "idle"}
            </span>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="Close Voice Orb"
              className="p-1 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        <canvas
          ref={canvasRef}
          width={240}
          height={240}
          aria-label="Audio reactive voice orb"
          className="w-[220px] h-[220px]"
        />

        {/* Live Transcript Caption Bar */}
        <div className="w-full min-h-[48px] px-3.5 py-2.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-xs text-[var(--text-secondary)] flex items-center justify-center">
          {voiceTranscript ||
            (isListening
              ? "Listening — speak naturally or say a voice macro (\"snip screen\", \"new chat\")..."
              : isSpeaking
              ? "Speaking — click Stop to barge in..."
              : "Tap Hold / Toggle Mic or enable Live Mode for hands-free conversation.")}
        </div>

        {/* Voice Preset Selector */}
        <div className="w-full flex items-center justify-between gap-2 text-xs">
          <span className="text-[var(--text-muted)] shrink-0">Voice Preset</span>
          <select
            aria-label="Voice Preset"
            value={selectedPreset}
            onChange={(e) => void applyPreset(e.target.value)}
            className="flex-1 px-2.5 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-xs outline-none"
          >
            {(voicePresets.length > 0
              ? voicePresets
              : [{ id: "aria", label: "Aria (Expressive)" }]
            ).map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
              </option>
            ))}
          </select>
        </div>

        {/* Primary Controls */}
        <div className="w-full flex items-center justify-center gap-2.5 pt-1">
          <button
            type="button"
            onClick={() => void api.voicePtt()}
            className={`px-4 py-2 rounded-xl text-xs font-semibold inline-flex items-center gap-1.5 transition ${
              isListening
                ? "bg-[var(--danger)] text-white"
                : "bg-[var(--accent)] text-white hover:brightness-110"
            }`}
          >
            {isListening ? <MicOff className="w-3.5 h-3.5" /> : <Mic className="w-3.5 h-3.5" />}
            {isListening ? "Stop Listening" : "Talk Now"}
          </button>

          <button
            type="button"
            onClick={() => void api.voiceLive(!voiceState.live_mode)}
            className={`px-3.5 py-2 rounded-xl text-xs font-semibold inline-flex items-center gap-1.5 border transition ${
              voiceState.live_mode
                ? "bg-[var(--ok)]/15 border-[var(--ok)]/40 text-[var(--ok)]"
                : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            }`}
          >
            <Radio className="w-3.5 h-3.5" />
            {voiceState.live_mode ? "Live ON" : "Live Mode"}
          </button>

          <button
            type="button"
            onClick={() => void api.voiceBargeIn()}
            title="Barge-in / Stop Speaking"
            className="px-3 py-2 rounded-xl text-xs font-medium bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--danger)] hover:bg-[var(--danger)]/15 inline-flex items-center gap-1"
          >
            <Square className="w-3 h-3" />
            Stop
          </button>
        </div>
      </div>
    </div>
  );
}
