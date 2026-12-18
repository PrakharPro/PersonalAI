import { useEffect } from "react";
import { Download, Plug, Trash2 } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

export function McpHubView() {
  const { mcpServers, mcpPresets, refreshMcp } = useWorkbenchStore();

  useEffect(() => {
    void refreshMcp();
  }, [refreshMcp]);

  return (
    <div className="flex-1 overflow-y-auto p-6 space-y-6">
      <div>
        <h2 className="text-lg font-semibold">1-Click MCP Hub</h2>
        <p className="text-xs text-[var(--text-secondary)]">
          Connect external Model Context Protocol servers to expand Kiri&apos;s tools instantly.
        </p>
      </div>

      <section className="space-y-2.5">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Installed Servers ({mcpServers.length})
        </h3>
        {mcpServers.length === 0 ? (
          <div className="p-4 rounded-xl glass-card text-xs text-[var(--text-muted)]">
            No MCP servers configured yet. Install a preset below.
          </div>
        ) : (
          <div className="space-y-2">
            {mcpServers.map((s) => (
              <div key={s.name} className="p-3 rounded-xl glass-card flex items-center justify-between text-xs">
                <div className="flex items-center gap-2">
                  <Plug className="w-4 h-4 text-[var(--accent)]" />
                  <div>
                    <div className="font-semibold">{s.name}</div>
                    <div className="font-mono text-[10px] text-[var(--text-muted)]">
                      {s.command} {s.args.join(" ")}
                    </div>
                  </div>
                </div>
                <button
                  onClick={() => void api.deleteMcp(s.name).then(() => refreshMcp())}
                  className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--danger)]"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="space-y-2.5">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
          Curated Presets
        </h3>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {mcpPresets.map((p) => (
            <div key={p.id} className="p-4 rounded-xl glass-card flex flex-col justify-between gap-3 text-xs">
              <div>
                <div className="font-semibold text-sm">{p.name}</div>
                <p className="text-[var(--text-secondary)] mt-1">{p.description}</p>
              </div>
              <button
                onClick={() => void api.installMcpPreset(p.id).then(() => refreshMcp())}
                className="self-start px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white font-medium inline-flex items-center gap-1.5 hover:opacity-90"
              >
                <Download className="w-3.5 h-3.5" /> Install Preset
              </button>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
