import { useEffect, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Download,
  Pause,
  Play,
  Plug,
  Plus,
  Trash2,
  Workflow,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { CapabilitiesTab, McpPreset, SkillItem } from "../types";

function describeCron(expr: string): string {
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr;
  const [m, h, dom, mon, dow] = parts;
  if (dom === "*" && mon === "*" && dow === "*" && /^\d+$/.test(m) && /^\d+$/.test(h)) {
    return `Daily at ${h.padStart(2, "0")}:${m.padStart(2, "0")}`;
  }
  if (m.startsWith("*/") && h === "*") return `Every ${m.slice(2)} min`;
  return expr;
}

export function CapabilitiesView() {
  const tab = useWorkbenchStore((s) => s.capabilitiesTab);
  const setTab = useWorkbenchStore((s) => s.setCapabilitiesTab);
  const skills = useWorkbenchStore((s) => s.skills);
  const automations = useWorkbenchStore((s) => s.automations);
  const mcpServers = useWorkbenchStore((s) => s.mcpServers);
  const mcpPresets = useWorkbenchStore((s) => s.mcpPresets);
  const refreshAutomationsAndSkills = useWorkbenchStore((s) => s.refreshAutomationsAndSkills);
  const refreshMcp = useWorkbenchStore((s) => s.refreshMcp);

  // Skills editor state
  const [selectedSlug, setSelectedSlug] = useState<string | null>(null);
  const [skName, setSkName] = useState("");
  const [skDesc, setSkDesc] = useState("");
  const [skTriggers, setSkTriggers] = useState("");
  const [skBody, setSkBody] = useState("");
  const [skSaved, setSkSaved] = useState(false);

  // MCP install / custom modal state
  const [installPreset, setInstallPreset] = useState<McpPreset | null>(null);
  const [envDraft, setEnvDraft] = useState<Record<string, string>>({});
  const [customModalOpen, setCustomModalOpen] = useState(false);
  const [customName, setCustomName] = useState("");
  const [customCmd, setCustomCmd] = useState("npx");
  const [customArgs, setCustomArgs] = useState("");

  // Automation form & logs
  const [autoName, setAutoName] = useState("");
  const [autoTrigger, setAutoTrigger] = useState("cron");
  const [autoExpr, setAutoExpr] = useState("0 9 * * *");
  const [autoPrompt, setAutoPrompt] = useState("");
  const [expandedAutoId, setExpandedAutoId] = useState<number | null>(null);
  const [autoToast, setAutoToast] = useState<string | null>(null);

  useEffect(() => {
    void refreshAutomationsAndSkills();
    void refreshMcp();
  }, [refreshAutomationsAndSkills, refreshMcp]);

  const loadSkillIntoEditor = (sk: SkillItem | null) => {
    if (!sk) {
      setSelectedSlug(null);
      setSkName("");
      setSkDesc("");
      setSkTriggers("");
      setSkBody("");
      return;
    }
    setSelectedSlug(sk.slug);
    setSkName(sk.name);
    setSkDesc(sk.description || "");
    setSkTriggers((sk.triggers || []).join(", "));
    setSkBody(sk.instructions || "");
  };

  useEffect(() => {
    if (!selectedSlug && skills.length > 0 && !skName) {
      loadSkillIntoEditor(skills[0]);
    }
  }, [skills, selectedSlug, skName]);

  const saveSkill = async () => {
    if (!skName.trim() || !skBody.trim()) return;
    const triggers = skTriggers
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);
    if (selectedSlug) {
      await api.updateSkill(selectedSlug, {
        name: skName.trim(),
        description: skDesc.trim(),
        triggers,
        instructions: skBody.trim(),
      });
    } else {
      await api.createSkill({
        name: skName.trim(),
        description: skDesc.trim(),
        triggers,
        instructions: skBody.trim(),
      });
    }
    await refreshAutomationsAndSkills();
    setSkSaved(true);
    window.setTimeout(() => setSkSaved(false), 1500);
  };

  const triggerPresetInstall = (p: McpPreset) => {
    if (p.env_keys && p.env_keys.length > 0) {
      const init: Record<string, string> = {};
      for (const k of p.env_keys) init[k] = "";
      setEnvDraft(init);
      setInstallPreset(p);
      return;
    }
    void api.installMcpPreset(p.id).then(() => refreshMcp());
  };

  const addCustomServer = async () => {
    if (!customName.trim() || !customCmd.trim()) return;
    const args = customArgs.trim() ? customArgs.trim().split(/\s+/) : [];
    await api.addMcpServer({ name: customName.trim(), command: customCmd.trim(), args });
    setCustomModalOpen(false);
    setCustomName("");
    setCustomArgs("");
    await refreshMcp();
  };

  const addAutomation = async () => {
    if (!autoName.trim() || !autoPrompt.trim()) return;
    await api.createAutomation({
      name: autoName.trim(),
      trigger_type: autoTrigger,
      trigger_config: autoTrigger === "cron" ? { expr: autoExpr.trim() } : { pattern: autoExpr.trim() },
      action_prompt: autoPrompt.trim(),
    });
    setAutoName("");
    setAutoPrompt("");
    await refreshAutomationsAndSkills();
  };

  const tabs: Array<{ id: CapabilitiesTab; label: string; count: number; icon: typeof Wrench }> = [
    { id: "skills", label: "Skills", count: skills.length, icon: Wrench },
    { id: "mcp", label: "MCP Servers", count: mcpServers.length, icon: Plug },
    { id: "automations", label: "Automations", count: automations.length, icon: Workflow },
  ];

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header & Sub-Tabs */}
      <div className="px-5 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <h2 className="text-sm font-semibold text-[var(--text-primary)]">Capabilities</h2>
        <div className="flex items-center p-0.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          {tabs.map((t) => {
            const Icon = t.icon;
            const active = tab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`px-3 py-1.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition ${
                  active
                    ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {t.label}
                <span className="font-mono text-[10px] opacity-70">{t.count}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* SKILLS: Master-Detail Markdown Editor */}
      {tab === "skills" && (
        <div className="flex-1 flex min-h-0">
          <div className="w-72 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col">
            <div className="p-2.5 border-b border-[var(--border-subtle)]">
              <button
                type="button"
                onClick={() => loadSkillIntoEditor(null)}
                className="w-full h-8 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center justify-center gap-1.5 hover:opacity-90"
              >
                <Plus className="w-3.5 h-3.5" /> New Skill
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {skills.map((sk) => (
                <button
                  key={sk.slug}
                  type="button"
                  onClick={() => loadSkillIntoEditor(sk)}
                  className={`w-full p-2.5 rounded-lg text-left transition ${
                    selectedSlug === sk.slug
                      ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                      : "hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  <div className="text-xs font-semibold text-[var(--text-primary)] truncate">{sk.name}</div>
                  <div className="text-[10.5px] text-[var(--text-muted)] truncate mt-0.5">{sk.description || sk.slug}</div>
                </button>
              ))}
            </div>
          </div>

          <div className="flex-1 overflow-y-auto p-5 space-y-3 text-xs">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <label className="space-y-1 block">
                <span className="text-[var(--text-secondary)] font-medium">Skill Name</span>
                <input
                  value={skName}
                  onChange={(e) => setSkName(e.target.value)}
                  placeholder="e.g. Full-Stack Refactor"
                  className="w-full px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                />
              </label>
              <label className="space-y-1 block">
                <span className="text-[var(--text-secondary)] font-medium">Triggers (comma-separated)</span>
                <input
                  value={skTriggers}
                  onChange={(e) => setSkTriggers(e.target.value)}
                  placeholder="deploy, nextjs, release"
                  className="w-full px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
                />
              </label>
            </div>
            <label className="space-y-1 block">
              <span className="text-[var(--text-secondary)] font-medium">Description</span>
              <input
                value={skDesc}
                onChange={(e) => setSkDesc(e.target.value)}
                placeholder="When should Kiri invoke this skill?"
                className="w-full px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
              />
            </label>
            <label className="space-y-1 block flex-1">
              <span className="text-[var(--text-secondary)] font-medium">Playbook Instructions (Markdown)</span>
              <textarea
                value={skBody}
                onChange={(e) => setSkBody(e.target.value)}
                rows={12}
                placeholder="Write step-by-step instructions Kiri should follow..."
                className="w-full px-3 py-2.5 rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)] font-mono text-[12px] leading-relaxed outline-none focus:border-[var(--accent)]"
              />
            </label>
            <div className="flex items-center justify-between pt-1">
              {selectedSlug ? (
                <button
                  type="button"
                  onClick={() =>
                    void api.deleteSkill(selectedSlug).then(() => {
                      loadSkillIntoEditor(null);
                      return refreshAutomationsAndSkills();
                    })
                  }
                  className="px-3 py-1.5 rounded-lg text-[var(--danger)] hover:bg-[var(--danger)]/15 inline-flex items-center gap-1.5"
                >
                  <Trash2 className="w-3.5 h-3.5" /> Delete Skill
                </button>
              ) : (
                <div />
              )}
              <button
                type="button"
                onClick={() => void saveSkill()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 hover:opacity-90"
              >
                {skSaved && <Check className="w-3.5 h-3.5" />}
                {skSaved ? "Saved" : selectedSlug ? "Save Skill" : "Create Skill"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* MCP SERVERS */}
      {tab === "mcp" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-6 text-xs">
          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="font-semibold uppercase tracking-wider text-[11px] text-[var(--text-muted)]">
                Installed Servers ({mcpServers.length})
              </h3>
              <button
                type="button"
                onClick={() => setCustomModalOpen(true)}
                className="px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 hover:opacity-90"
              >
                <Plus className="w-3.5 h-3.5" /> Custom Server
              </button>
            </div>

            {mcpServers.length === 0 ? (
              <div className="p-6 rounded-xl glass-card text-center text-[var(--text-muted)]">
                No MCP servers connected yet. Pick a preset below or add a custom command.
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                {mcpServers.map((s) => (
                  <div key={s.name} className="p-3.5 rounded-xl glass-card flex items-center justify-between gap-3">
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span
                          className={`w-2 h-2 rounded-full shrink-0 ${
                            s.connected ? "bg-[var(--ok)]" : "bg-[var(--warn)]"
                          }`}
                        />
                        <span className="font-semibold text-[var(--text-primary)] truncate">{s.name}</span>
                        {typeof s.tool_count === "number" && (
                          <span className="px-1.5 py-0.2 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px]">
                            {s.tool_count} tools
                          </span>
                        )}
                      </div>
                      <div className="font-mono text-[10.5px] text-[var(--text-muted)] truncate pl-4">
                        {s.command} {s.args.join(" ")}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => void api.deleteMcp(s.name).then(() => refreshMcp())}
                      className="p-1.5 rounded-lg hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                      title="Remove server"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="space-y-3">
            <h3 className="font-semibold uppercase tracking-wider text-[11px] text-[var(--text-muted)]">
              Curated Presets
            </h3>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {mcpPresets.map((p) => (
                <div key={p.id} className="p-4 rounded-xl glass-card flex flex-col justify-between gap-3">
                  <div className="space-y-1">
                    <div className="font-semibold text-sm text-[var(--text-primary)]">{p.name}</div>
                    <p className="text-[var(--text-secondary)]">{p.description}</p>
                    {p.env_keys && p.env_keys.length > 0 && (
                      <div className="text-[10.5px] font-mono text-[var(--warn)]">
                        Requires: {p.env_keys.join(", ")}
                      </div>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => triggerPresetInstall(p)}
                    className="self-start px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-strong)] hover:border-[var(--accent)] text-[var(--text-primary)] font-medium inline-flex items-center gap-1.5 transition"
                  >
                    <Download className="w-3.5 h-3.5 text-[var(--accent)]" /> Install
                  </button>
                </div>
              ))}
            </div>
          </section>
        </div>
      )}

      {/* AUTOMATIONS */}
      {tab === "automations" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
          {autoToast && (
            <div className="px-3 py-2 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] font-medium">
              {autoToast}
            </div>
          )}

          <div className="p-4 rounded-xl glass-card grid grid-cols-1 md:grid-cols-4 gap-2">
            <input
              value={autoName}
              onChange={(e) => setAutoName(e.target.value)}
              placeholder="Automation name"
              className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <select
              value={autoTrigger}
              onChange={(e) => setAutoTrigger(e.target.value)}
              className="px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none"
            >
              <option value="cron">Cron Schedule</option>
              <option value="file_created">File Created</option>
              <option value="app_event">App Event</option>
              <option value="system_threshold">System Threshold</option>
            </select>
            <input
              value={autoExpr}
              onChange={(e) => setAutoExpr(e.target.value)}
              placeholder="0 9 * * * or folder/app"
              className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none"
            />
            <div className="flex gap-1.5">
              <input
                value={autoPrompt}
                onChange={(e) => setAutoPrompt(e.target.value)}
                placeholder="Prompt to execute"
                className="flex-1 min-w-0 px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
              />
              <button
                type="button"
                onClick={() => void addAutomation()}
                className="px-3 py-2 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
              >
                <Plus className="w-3.5 h-3.5" /> Add
              </button>
            </div>
          </div>

          <div className="space-y-2">
            {automations.map((a) => {
              const expr = String(a.trigger_config?.expr || a.trigger_config?.pattern || "");
              const expanded = expandedAutoId === a.id;
              return (
                <div key={a.id} className="rounded-xl glass-card overflow-hidden">
                  <div className="p-3.5 flex items-center justify-between gap-3">
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className={`font-semibold ${a.enabled ? "text-[var(--text-primary)]" : "text-[var(--text-muted)] line-through"}`}>
                          {a.name}
                        </span>
                        <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px]">
                          {a.trigger_type === "cron" ? describeCron(expr) : a.trigger_type}
                        </span>
                        {a.run_count > 0 && (
                          <span className="text-[10.5px] font-mono text-[var(--text-muted)]">
                            {a.run_count} run{a.run_count === 1 ? "" : "s"}
                            {a.last_status ? ` • ${a.last_status}` : ""}
                          </span>
                        )}
                      </div>
                      <div className="text-[var(--text-secondary)] truncate">{a.action_prompt}</div>
                    </div>

                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => void api.updateAutomation(a.id, { enabled: !a.enabled }).then(() => refreshAutomationsAndSkills())}
                        title={a.enabled ? "Pause automation" : "Enable automation"}
                        className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                      >
                        {a.enabled ? <Pause className="w-3.5 h-3.5 text-[var(--warn)]" /> : <Play className="w-3.5 h-3.5 text-[var(--ok)]" />}
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          void api.runAutomation(a.id).then(() => {
                            setAutoToast(`Triggered "${a.name}"`);
                            window.setTimeout(() => setAutoToast(null), 2600);
                            return refreshAutomationsAndSkills();
                          })
                        }
                        title="Run Now"
                        className="px-2 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] font-medium hover:bg-[var(--ok)]/25"
                      >
                        Run Now
                      </button>
                      {a.last_output && (
                        <button
                          type="button"
                          onClick={() => setExpandedAutoId(expanded ? null : a.id)}
                          className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                        >
                          {expanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => void api.deleteAutomation(a.id).then(() => refreshAutomationsAndSkills())}
                        className="p-1.5 rounded-lg hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                        title="Delete"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                  {expanded && a.last_output && (
                    <pre className="px-4 py-3 border-t border-[var(--border-subtle)] bg-[var(--code-bg)] font-mono text-[11px] whitespace-pre-wrap text-[var(--code-text)] max-h-48 overflow-y-auto">
                      {a.last_output}
                    </pre>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* MCP Preset Env-Key Modal */}
      {installPreset && (
        <div className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4" onClick={() => setInstallPreset(null)}>
          <div className="w-full max-w-md rounded-2xl glass-modal p-5 space-y-4 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Install {installPreset.name}</h3>
              <button type="button" onClick={() => setInstallPreset(null)}><X className="w-4 h-4" /></button>
            </div>
            {(installPreset.env_keys || []).map((k) => (
              <label key={k} className="block space-y-1">
                <span className="font-mono text-[11px] text-[var(--text-secondary)]">{k}</span>
                <input
                  type="password"
                  value={envDraft[k] || ""}
                  onChange={(e) => setEnvDraft((p) => ({ ...p, [k]: e.target.value }))}
                  placeholder={`Enter ${k}`}
                  className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
                />
              </label>
            ))}
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setInstallPreset(null)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                onClick={() =>
                  void api.installMcpPreset(installPreset.id, envDraft).then(() => {
                    setInstallPreset(null);
                    return refreshMcp();
                  })
                }
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold"
              >
                Install Server
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Custom MCP Server Modal */}
      {customModalOpen && (
        <div className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4" onClick={() => setCustomModalOpen(false)}>
          <div className="w-full max-w-md rounded-2xl glass-modal p-5 space-y-3 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Add Custom MCP Server</h3>
              <button type="button" onClick={() => setCustomModalOpen(false)}><X className="w-4 h-4" /></button>
            </div>
            <input
              value={customName}
              onChange={(e) => setCustomName(e.target.value)}
              placeholder="Server name (e.g. postgres)"
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <input
              value={customCmd}
              onChange={(e) => setCustomCmd(e.target.value)}
              placeholder="Command (e.g. npx, uvx, python)"
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none"
            />
            <input
              value={customArgs}
              onChange={(e) => setCustomArgs(e.target.value)}
              placeholder="Arguments (space-separated)"
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none"
            />
            <div className="flex justify-end gap-2 pt-1">
              <button type="button" onClick={() => setCustomModalOpen(false)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                onClick={() => void addCustomServer()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold"
              >
                Add Server
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
