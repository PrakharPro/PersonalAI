import { useEffect, type DragEvent } from "react";
import { ChatStage } from "./components/ChatStage";
import { Composer } from "./components/Composer";
import { InspectorDrawer } from "./components/InspectorDrawer";
import { LeftRail } from "./components/LeftRail";
import { TopBar } from "./components/TopBar";
import { useWorkbenchStore } from "./store";
import { AutomationsSkillsView } from "./views/AutomationsSkillsView";
import { McpHubView } from "./views/McpHubView";
import { MemoryJournalView } from "./views/MemoryJournalView";
import { RunsView } from "./views/RunsView";
import { StudioView } from "./views/StudioView";
import { wsClient } from "./ws";

export function App() {
  const {
    nav,
    wsUrl,
    ready,
    statusText,
    mobileRailOpen,
    inspectorOpen,
    bootstrap,
    createThread,
    setMobileRailOpen,
    setInspector,
  } = useWorkbenchStore();

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (!ready) return;
    wsClient.connect(wsUrl);
    return () => wsClient.stop();
  }, [ready, wsUrl]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && !e.altKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        window.dispatchEvent(new CustomEvent("kiri:focus-thread-search"));
        return;
      }
      if (mod && !e.altKey && e.key.toLowerCase() === "n") {
        e.preventDefault();
        void createThread("New Chat");
        return;
      }
      if (e.key === "Escape") {
        if (mobileRailOpen) {
          setMobileRailOpen(false);
        } else if (inspectorOpen && window.innerWidth < 768) {
          setInspector(false);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [createThread, inspectorOpen, mobileRailOpen, setInspector, setMobileRailOpen]);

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
        <main
          className="flex-1 flex flex-col min-w-0 min-h-0"
          onDragOver={(e) => {
            if (nav === "chat" && e.dataTransfer?.types?.includes("Files")) {
              e.preventDefault();
            }
          }}
          onDrop={handleChatDrop}
        >
          {nav === "chat" && (
            <>
              <ChatStage />
              <Composer />
            </>
          )}
          {nav === "runs" && <RunsView />}
          {nav === "automations" && <AutomationsSkillsView />}
          {nav === "memory" && <MemoryJournalView />}
          {nav === "mcp" && <McpHubView />}
          {nav === "studio" && <StudioView />}
        </main>
        <InspectorDrawer />
      </div>
    </div>
  );
}
