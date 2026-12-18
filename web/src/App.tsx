import { useEffect } from "react";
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
  const { nav, wsUrl, ready, bootstrap } = useWorkbenchStore();

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  useEffect(() => {
    if (!ready) return;
    wsClient.connect(wsUrl);
    return () => wsClient.stop();
  }, [ready, wsUrl]);

  return (
    <div className="h-screen w-screen flex flex-col bg-[var(--bg-base)] text-[var(--text-primary)] overflow-hidden">
      <TopBar />
      <div className="flex-1 flex min-h-0">
        <LeftRail />
        <main className="flex-1 flex flex-col min-w-0 min-h-0">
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
