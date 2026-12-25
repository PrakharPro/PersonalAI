import { useEffect, type DragEvent } from "react";
import { CanvasPane } from "./components/CanvasPane";
import { useCelestiaLayoutStore } from "./components/celestia/celestiaLayoutStore";
import { ChatStage } from "./components/ChatStage";
import { CommandPalette } from "./components/CommandPalette";
import { Composer } from "./components/Composer";
import { EntityMedallion } from "./components/EntityVisuals";
import { LeftRail } from "./components/LeftRail";
import { SettingsModal } from "./components/SettingsModal";
import { TerminalDrawer } from "./components/TerminalDrawer";
import { TopBar } from "./components/TopBar";
import { VoiceOrbOverlay } from "./components/VoiceOrbOverlay";
import { useWorkbenchStore } from "./store";
import { CapabilitiesView } from "./views/CapabilitiesView";
import { CelestiaView } from "./views/CelestiaView";
import { CommandCenterView } from "./views/CommandCenterView";
import { MemoryJournalView } from "./views/MemoryJournalView";
import { RunsView } from "./views/RunsView";
import { wsClient } from "./ws";

export function App() {
  const nav = useWorkbenchStore((s) => s.nav);
  const wsUrl = useWorkbenchStore((s) => s.wsUrl);
  const ready = useWorkbenchStore((s) => s.ready);
  const statusText = useWorkbenchStore((s) => s.statusText);
  const mobileRailOpen = useWorkbenchStore((s) => s.mobileRailOpen);
  const canvasOpen = useWorkbenchStore((s) => s.canvasOpen);
  const commandPaletteOpen = useWorkbenchStore((s) => s.commandPaletteOpen);
  const settingsModalOpen = useWorkbenchStore((s) => s.settingsModalOpen);
  const voiceOrbOpen = useWorkbenchStore((s) => s.voiceOrbOpen);

  const bootstrap = useWorkbenchStore((s) => s.bootstrap);
  const createThread = useWorkbenchStore((s) => s.createThread);
  const setMobileRailOpen = useWorkbenchStore((s) => s.setMobileRailOpen);
  const setCanvasOpen = useWorkbenchStore((s) => s.setCanvasOpen);
  const toggleTerminal = useWorkbenchStore((s) => s.toggleTerminal);
  const setVoiceOrbOpen = useWorkbenchStore((s) => s.setVoiceOrbOpen);
  const setCommandPaletteOpen = useWorkbenchStore((s) => s.setCommandPaletteOpen);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const closeSettingsModal = useWorkbenchStore((s) => s.closeSettingsModal);
  const toggleRail = useWorkbenchStore((s) => s.toggleRail);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const celestiaToasts = useWorkbenchStore((s) => s.celestiaToasts);
  const dismissCelestiaToast = useWorkbenchStore((s) => s.dismissCelestiaToast);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (!ready) return;
    wsClient.connect(wsUrl);
    return () => wsClient.stop();
  }, [ready, wsUrl]);

  // Native host (ui/workbench_host.py) deep-link: kiri:workbench-navigate { route, thread_id }
  useEffect(() => {
    const onNavigate = (ev: Event) => {
      const detail = ((ev as CustomEvent).detail || {}) as { route?: string; thread_id?: string };
      useWorkbenchStore
        .getState()
        .navigateRoute(String(detail.route || "chat"), detail.thread_id ? String(detail.thread_id) : undefined);
    };
    window.addEventListener("kiri:workbench-navigate", onNavigate);
    return () => window.removeEventListener("kiri:workbench-navigate", onNavigate);
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      const k = e.key.toLowerCase();

      if (mod && !e.altKey && (e.code === "KeyK" || k === "k")) {
        if (nav === "celestia" && !e.shiftKey) {
          // Handled by CelestiaView's useCelestiaShortcuts (Cmd/Ctrl+K -> CelestiaQuickPalette)
          if (commandPaletteOpen) setCommandPaletteOpen(false);
          return;
        }
        e.preventDefault();
        if (nav === "celestia") {
          useCelestiaLayoutStore.getState().setQuickPaletteOpen(false);
        }
        setCommandPaletteOpen(!commandPaletteOpen);
        return;
      }
      if (mod && !e.altKey && k === "n") {
        e.preventDefault();
        void createThread("New Chat");
        return;
      }
      if (mod && !e.altKey && k === "b") {
        e.preventDefault();
        toggleRail();
        return;
      }
      if (mod && !e.altKey && e.key === "\\") {
        e.preventDefault();
        if (nav === "celestia") {
          useCelestiaLayoutStore.getState().toggleRightInspector();
        } else {
          setCanvasOpen(!canvasOpen);
        }
        return;
      }
      if (mod && !e.altKey && !e.shiftKey && k === "j") {
        e.preventDefault();
        toggleTerminal();
        return;
      }
      if (mod && e.shiftKey && !e.altKey && k === "v") {
        e.preventDefault();
        setVoiceOrbOpen(!voiceOrbOpen);
        return;
      }
      if (mod && !e.altKey && e.key === ",") {
        e.preventDefault();
        openSettingsModal("general");
        return;
      }
      if (mod && !e.altKey && k === "0") {
        e.preventDefault();
        setNav("command");
        return;
      }
      if (mod && !e.altKey && k === "1") {
        e.preventDefault();
        setNav("chat");
        return;
      }
      if (mod && !e.altKey && k === "2") {
        e.preventDefault();
        setNav("runs");
        return;
      }
      if (mod && !e.altKey && k === "3") {
        e.preventDefault();
        setNav("capabilities");
        return;
      }
      if (mod && !e.altKey && k === "4") {
        e.preventDefault();
        setNav("memory");
        return;
      }
      if (mod && !e.altKey && k === "5") {
        e.preventDefault();
        setNav("celestia");
        return;
      }
      if (e.key === "Escape") {
        if (nav === "celestia" && useCelestiaLayoutStore.getState().quickPaletteOpen) return;
        if (commandPaletteOpen) setCommandPaletteOpen(false);
        else if (voiceOrbOpen) setVoiceOrbOpen(false);
        else if (settingsModalOpen) closeSettingsModal();
        else if (mobileRailOpen) setMobileRailOpen(false);
        else if (canvasOpen && window.innerWidth < 768) setCanvasOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    canvasOpen,
    closeSettingsModal,
    commandPaletteOpen,
    createThread,
    mobileRailOpen,
    nav,
    openSettingsModal,
    setCanvasOpen,
    setCommandPaletteOpen,
    setMobileRailOpen,
    setNav,
    setVoiceOrbOpen,
    settingsModalOpen,
    toggleRail,
    toggleTerminal,
    voiceOrbOpen,
  ]);

  const handleChatDrop = (e: DragEvent<HTMLElement>) => {
    if (nav !== "chat") return;
    const files = Array.from(e.dataTransfer?.files || []);
    if (files.length === 0) return;
    e.preventDefault();
    window.dispatchEvent(new CustomEvent<File[]>("kiri:drop-files", { detail: files }));
  };

  return (
    <div className="h-screen w-screen flex flex-col bg-[var(--bg-base)] text-[var(--text-primary)] overflow-hidden">
      <TopBar />
      <div className="sr-only" aria-live="polite">
        {statusText}
      </div>
      <div className="flex-1 flex min-h-0 relative">
        <LeftRail />
        <div className="flex-1 flex flex-col min-w-0 min-h-0">
          <div className="flex-1 flex min-w-0 min-h-0">
            <main
              className="flex-1 flex flex-col min-w-0 min-h-0 bg-[var(--bg-base)]"
              onDragOver={(e) => {
                if (nav === "chat" && e.dataTransfer?.types?.includes("Files")) {
                  e.preventDefault();
                }
              }}
              onDrop={handleChatDrop}
            >
              {nav === "command" && <CommandCenterView />}
              {nav === "chat" && (
                <>
                  <ChatStage />
                  <Composer />
                </>
              )}
              {nav === "runs" && <RunsView />}
              {nav === "capabilities" && <CapabilitiesView />}
              {nav === "memory" && <MemoryJournalView />}
              {nav === "celestia" && <CelestiaView />}
            </main>
            {nav === "chat" && <CanvasPane />}
          </div>
          <TerminalDrawer />
        </div>
      </div>

      <CommandPalette />
      <SettingsModal />
      <VoiceOrbOverlay />

      {celestiaToasts.length > 0 && (
        <div
          aria-live="polite"
          className="fixed top-14 right-4 z-40 pointer-events-none flex flex-col gap-2 max-w-xs"
        >
          {celestiaToasts.map((toast) => (
            <div
              key={toast.id}
              className="cel-toast pointer-events-auto p-2.5 flex items-start gap-2.5 text-xs"
            >
              <EntityMedallion
                entityId={toast.entity_id || "heavenly_principles"}
                size="sm"
                variant="orbital"
              />
              <div className="min-w-0 flex-1">
                <div className="font-semibold" style={{ color: "var(--cel-gold)" }}>
                  {toast.title}
                </div>
                <div
                  className="text-[11px] line-clamp-2 mt-0.5"
                  style={{ color: "var(--cel-text-2)" }}
                >
                  {toast.body}
                </div>
                <div className="flex items-center gap-2 mt-2">
                  <button
                    type="button"
                    onClick={() => {
                      dismissCelestiaToast(toast.id);
                      openCelestiaTab(toast.target_tab || "throne", toast.shade_id, toast.meeting_id);
                    }}
                    className="px-2.5 py-1 rounded-[var(--cel-r-control)] text-[10.5px] font-semibold border transition hover:brightness-110"
                    style={{
                      backgroundColor: "var(--cel-gold-soft)",
                      borderColor: "var(--cel-gold-line)",
                      color: "var(--cel-gold)",
                    }}
                  >
                    {toast.action_label || "View Throne"}
                  </button>
                  <button
                    type="button"
                    onClick={() => dismissCelestiaToast(toast.id)}
                    className="px-2 py-1 rounded-[var(--cel-r-control)] text-[10.5px] transition hover:opacity-90"
                    style={{ color: "var(--cel-text-3)" }}
                  >
                    Dismiss
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
