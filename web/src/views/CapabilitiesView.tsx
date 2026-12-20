import { useEffect, useState } from "react";
import {
  ArrowDown,
  Check,
  ChevronDown,
  ChevronRight,
  Download,
  GitBranch,
  Hammer,
  LayoutGrid,
  Loader2,
  Pause,
  Play,
  Plug,
  Plus,
  Save,
  Trash2,
  Workflow,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import { AppStudioPanel } from "../components/AppStudioPanel";
import { useWorkbenchStore } from "../store";
import type { CapabilitiesTab, ForgedToolInfo, McpPreset, SkillItem, WorkflowDef, WorkflowNodeDef, WorkflowNodeKind, WorkflowRunInfo } from "../types";

const MCP_CATEGORIES = ["All", "Dev", "Browser", "Data", "Productivity"] as const;
const NODE_KINDS: Array<{ id: WorkflowNodeKind; label: string }> = [
  { id: "prompt", label: "Prompt" },
  { id: "shell", label: "Shell" },
  { id: "python", label: "Python" },
  { id: "web_fetch", label: "Web Fetch" },
  { id: "research", label: "Research" },
  { id: "canvas", label: "Canvas" },
  { id: "notify", label: "Notify" },
];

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
  const workflows = useWorkbenchStore((s) => s.workflows);
  const workflowRuns = useWorkbenchStore((s) => s.workflowRuns);
  const refreshWorkflows = useWorkbenchStore((s) => s.refreshWorkflows);
  const forgedTools = useWorkbenchStore((s) => s.forgedTools);
  const refreshForgedTools = useWorkbenchStore((s) => s.refreshForgedTools);
  const miniApps = useWorkbenchStore((s) => s.miniApps);
  const refreshMiniApps = useWorkbenchStore((s) => s.refreshMiniApps);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const activeThreadId = useWorkbenchStore((s) => s.runtime.active_thread_id);

  // Forged Tools state
  const [selectedForgeName, setSelectedForgeName] = useState<string | null>(null);
  const [forgedDetail, setForgedDetail] = useState<ForgedToolInfo | null>(null);
  const [forgeTestOut, setForgeTestOut] = useState<string | null>(null);
  const [forgeModalOpen, setForgeModalOpen] = useState(false);
  const [newToolName, setNewToolName] = useState("");
  const [newToolDesc, setNewToolDesc] = useState("");
  const [newToolCode, setNewToolCode] = useState(
    "async def run(args: dict, ctx):\n    text = str(args.get('text', ''))\n    return {'ok': True, 'length': len(text), 'upper': text.upper()}\n"
  );
  const [forgingBusy, setForgingBusy] = useState(false);
  const [forgeErr, setForgeErr] = useState<string | null>(null);

  // MCP App Store category filter
  const [mcpCategory, setMcpCategory] = useState<string>("All");

  // Visual Workflow Pipeline Builder state
  const [selectedWfId, setSelectedWfId] = useState<string | null>(null);
  const [wfName, setWfName] = useState("");
  const [wfDesc, setWfDesc] = useState("");
  const [wfNodes, setWfNodes] = useState<WorkflowNodeDef[]>([]);
  const [wfInput, setWfInput] = useState("");
  const [wfSaved, setWfSaved] = useState(false);
  const [wfRunning, setWfRunning] = useState(false);
  const [activeWfRun, setActiveWfRun] = useState<WorkflowRunInfo | null>(null);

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
    void refreshWorkflows();
    void refreshForgedTools();
    void refreshMiniApps();
  }, [refreshAutomationsAndSkills, refreshMcp, refreshWorkflows, refreshForgedTools, refreshMiniApps]);

  useEffect(() => {
    if (tab !== "forge") return;
    const target = selectedForgeName || forgedTools[0]?.name || null;
    if (!target) {
      setForgedDetail(null);
      return;
    }
    if (!selectedForgeName) setSelectedForgeName(target);
    void api
      .getForgedTool(target)
      .then((res) => setForgedDetail(res.tool))
      .catch(() => {
        const local = forgedTools.find((t) => t.name === target) || null;
        setForgedDetail(local);
      });
  }, [tab, selectedForgeName, forgedTools]);

  const submitForgeTool = async () => {
    if (!newToolName.trim() || !newToolCode.trim() || forgingBusy) return;
    setForgingBusy(true);
    setForgeErr(null);
    try {
      const res = await api.forgeTool({
        name: newToolName.trim(),
        description: newToolDesc.trim() || `Forged tool ${newToolName.trim()}`,
        code: newToolCode,
      });
      if (!res.ok) {
        setForgeErr(res.error || "Tool forge verification failed");
        return;
      }
      setForgeModalOpen(false);
      setSelectedForgeName(newToolName.trim());
      setNewToolName("");
      setNewToolDesc("");
      await refreshForgedTools();
    } catch (e) {
      setForgeErr(e instanceof Error ? e.message : "Forge failed");
    } finally {
      setForgingBusy(false);
    }
  };

  const loadWorkflowIntoBuilder = (wf: WorkflowDef | null) => {
    if (!wf) {
      setSelectedWfId(null);
      setWfName("New Pipeline");
      setWfDesc("");
      setWfNodes([
        { id: "step_1", label: "Step 1", kind: "prompt", config: { prompt: "{{input}}" }, on_error: "stop" },
      ]);
      return;
    }
    setSelectedWfId(wf.id);
    setWfName(wf.name || "");
    setWfDesc(wf.description || "");
    setWfNodes(Array.isArray(wf.nodes) ? wf.nodes.map((n) => ({ ...n, config: { ...(n.config || {}) } })) : []);
  };

  useEffect(() => {
    if (tab === "workflows" && !selectedWfId && workflows.length > 0 && !wfName) {
      loadWorkflowIntoBuilder(workflows[0]);
    }
  }, [tab, workflows, selectedWfId, wfName]);

  const addWorkflowNode = (kind: WorkflowNodeKind) => {
    const idx = wfNodes.length + 1;
    const defaultCfg: Record<string, unknown> =
      kind === "shell"
        ? { command: "echo {{prev.output}}" }
        : kind === "python"
        ? { code: "print('step output')" }
        : kind === "web_fetch"
        ? { url: "{{prev.output}}" }
        : kind === "research"
        ? { query: "{{input}}" }
        : kind === "canvas"
        ? { title: "Pipeline Output", content: "{{prev.output}}", kind: "markdown" }
        : kind === "notify"
        ? { message: "Pipeline done: {{prev.output}}" }
        : { prompt: "{{prev.output}}" };
    setWfNodes((prev) => [
      ...prev,
      {
        id: `step_${idx}`,
        label: `${kind.replace("_", " ")} #${idx}`,
        kind,
        config: defaultCfg,
        on_error: "stop",
      },
    ]);
  };

  const updateNodeField = (idx: number, patch: Partial<WorkflowNodeDef>) => {
    setWfNodes((prev) => prev.map((n, i) => (i === idx ? { ...n, ...patch } : n)));
  };

  const updateNodePrimaryValue = (idx: number, val: string) => {
    setWfNodes((prev) =>
      prev.map((n, i) => {
        if (i !== idx) return n;
        const k = String(n.kind || "prompt");
        const field =
          k === "shell"
            ? "command"
            : k === "python"
            ? "code"
            : k === "web_fetch"
            ? "url"
            : k === "research"
            ? "query"
            : k === "canvas"
            ? "content"
            : k === "notify"
            ? "message"
            : "prompt";
        return { ...n, config: { ...(n.config || {}), [field]: val } };
      })
    );
  };

  const getNodePrimaryValue = (n: WorkflowNodeDef): string => {
    const c = n.config || {};
    return String(c.prompt ?? c.command ?? c.code ?? c.url ?? c.query ?? c.content ?? c.message ?? "");
  };

  const saveWorkflowPipeline = async () => {
    if (!wfName.trim()) return;
    const res = await api.saveWorkflow({
      ...(selectedWfId ? { id: selectedWfId } : {}),
      name: wfName.trim(),
      description: wfDesc.trim(),
      nodes: wfNodes,
    });
    if (res.workflow?.id) setSelectedWfId(res.workflow.id);
    await refreshWorkflows();
    setWfSaved(true);
    window.setTimeout(() => setWfSaved(false), 1500);
  };

  const runCurrentWorkflow = async () => {
    let targetId = selectedWfId;
    if (!targetId) {
      if (!wfName.trim()) return;
      const saved = await api.saveWorkflow({
        name: wfName.trim(),
        description: wfDesc.trim(),
        nodes: wfNodes,
      });
      targetId = saved.workflow?.id || null;
      if (targetId) setSelectedWfId(targetId);
      await refreshWorkflows();
    }
    if (!targetId) return;
    setWfRunning(true);
    try {
      const res = await api.runWorkflow(targetId, {
        input: wfInput,
        workspace: activeWorkspace || undefined,
        thread_id: activeThreadId || "default",
      });
      setActiveWfRun(res.run || null);
      await refreshWorkflows();
    } finally {
      setWfRunning(false);
    }
  };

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
    { id: "workflows", label: "Workflows", count: workflows.length, icon: GitBranch },
    { id: "forge", label: "Forged Tools", count: forgedTools.length, icon: Hammer },
    { id: "apps", label: "App Studio", count: miniApps.length, icon: LayoutGrid },
  ];

  const filteredMcpPresets =
    mcpCategory === "All"
      ? mcpPresets
      : mcpPresets.filter(
          (p) => String(p.category || "Dev").toLowerCase() === mcpCategory.toLowerCase()
        );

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
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="font-semibold uppercase tracking-wider text-[11px] text-[var(--text-muted)]">
                MCP App Store ({filteredMcpPresets.length})
              </h3>
              <div className="flex flex-wrap items-center gap-1">
                {MCP_CATEGORIES.map((cat) => (
                  <button
                    key={cat}
                    type="button"
                    onClick={() => setMcpCategory(cat)}
                    className={`px-2.5 py-1 rounded-full text-[11px] font-medium border transition ${
                      mcpCategory === cat
                        ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                        : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {cat}
                  </button>
                ))}
              </div>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
              {filteredMcpPresets.map((p) => (
                <div key={p.id} className="p-4 rounded-xl glass-card flex flex-col justify-between gap-3">
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <div className="font-semibold text-sm text-[var(--text-primary)]">{p.name}</div>
                      {p.category && (
                        <span className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-muted)]">
                          {p.category}
                        </span>
                      )}
                    </div>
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

      {/* VISUAL WORKFLOWS PIPELINE BUILDER */}
      {tab === "workflows" && (
        <div className="flex-1 flex min-h-0">
          <div className="w-72 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col">
            <div className="p-2.5 border-b border-[var(--border-subtle)]">
              <button
                type="button"
                onClick={() => loadWorkflowIntoBuilder(null)}
                className="w-full h-8 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center justify-center gap-1.5 hover:opacity-90"
              >
                <Plus className="w-3.5 h-3.5" /> New Pipeline
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {workflows.map((wf) => (
                <button
                  key={wf.id}
                  type="button"
                  onClick={() => loadWorkflowIntoBuilder(wf)}
                  className={`w-full p-2.5 rounded-lg text-left transition ${
                    selectedWfId === wf.id
                      ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                      : "hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  <div className="text-xs font-semibold text-[var(--text-primary)] truncate">{wf.name}</div>
                  <div className="text-[10.5px] text-[var(--text-muted)] truncate mt-0.5">
                    {(wf.nodes || []).length} steps • {wf.description || wf.id}
                  </div>
                </button>
              ))}
              {workflows.length === 0 && (
                <div className="p-4 text-center text-[11px] text-[var(--text-muted)]">
                  Click New Pipeline to build a multi-step visual workflow.
                </div>
              )}
            </div>
          </div>

          <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex-1 min-w-[220px] grid grid-cols-1 md:grid-cols-2 gap-2">
                <input
                  value={wfName}
                  onChange={(e) => setWfName(e.target.value)}
                  placeholder="Pipeline name (e.g. PR & Diff Reviewer)"
                  className="px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] font-semibold outline-none focus:border-[var(--accent)]"
                />
                <input
                  value={wfDesc}
                  onChange={(e) => setWfDesc(e.target.value)}
                  placeholder="Short description..."
                  className="px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                />
              </div>
              <div className="flex items-center gap-1.5">
                {selectedWfId && (
                  <button
                    type="button"
                    onClick={() =>
                      void api.deleteWorkflow(selectedWfId).then(() => {
                        setSelectedWfId(null);
                        setWfName("");
                        setWfNodes([]);
                        return refreshWorkflows();
                      })
                    }
                    className="px-2.5 py-2 rounded-lg text-[var(--danger)] hover:bg-[var(--danger)]/15"
                    title="Delete workflow"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => void saveWorkflowPipeline()}
                  className="px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-strong)] font-semibold inline-flex items-center gap-1.5 hover:bg-[var(--bg-hover)]"
                >
                  {wfSaved ? <Check className="w-3.5 h-3.5 text-[var(--ok)]" /> : <Save className="w-3.5 h-3.5" />}
                  {wfSaved ? "Saved" : "Save"}
                </button>
                <button
                  type="button"
                  disabled={wfRunning || wfNodes.length === 0}
                  onClick={() => void runCurrentWorkflow()}
                  className="px-3.5 py-2 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
                >
                  {wfRunning ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                  Run Pipeline
                </button>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2 p-2.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
              <span className="text-[11px] font-medium text-[var(--text-secondary)]">Run Input:</span>
              <input
                value={wfInput}
                onChange={(e) => setWfInput(e.target.value)}
                placeholder="Initial {{input}} value..."
                className="flex-1 min-w-[180px] bg-transparent text-xs outline-none"
              />
              <span className="text-[10px] font-mono text-[var(--text-muted)]">
                Tokens: {"{{input}}"} • {"{{prev.output}}"} • {"{{workspace}}"}
              </span>
            </div>

            {/* Visual Step Nodes */}
            <div className="space-y-1.5">
              {wfNodes.map((node, idx) => {
                const runStep = activeWfRun?.steps?.find((s) => s.node_id === node.id);
                return (
                  <div key={node.id || idx} className="flex flex-col items-center">
                    <div className="w-full p-3.5 rounded-xl glass-card space-y-2">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px]">
                            #{idx + 1} {node.id}
                          </span>
                          <select
                            value={node.kind}
                            onChange={(e) => updateNodeField(idx, { kind: e.target.value })}
                            className="px-2 py-1 rounded bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] text-[11px]"
                          >
                            {NODE_KINDS.map((nk) => (
                              <option key={nk.id} value={nk.id}>
                                {nk.label}
                              </option>
                            ))}
                          </select>
                          <input
                            value={node.label}
                            onChange={(e) => updateNodeField(idx, { label: e.target.value })}
                            className="px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-xs font-medium outline-none"
                          />
                        </div>
                        <div className="flex items-center gap-1.5">
                          {runStep && (
                            <span
                              className={`px-2 py-0.5 rounded-full text-[10px] font-mono ${
                                runStep.status === "completed"
                                  ? "bg-[var(--ok)]/15 text-[var(--ok)]"
                                  : runStep.status === "failed"
                                  ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                                  : "bg-[var(--accent-soft)] text-[var(--accent)]"
                              }`}
                            >
                              {runStep.status}
                              {runStep.duration_ms ? ` • ${runStep.duration_ms}ms` : ""}
                            </span>
                          )}
                          <button
                            type="button"
                            onClick={() => updateNodePrimaryValue(idx, `${getNodePrimaryValue(node)} {{prev.output}}`.trim())}
                            className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[10px] text-[var(--accent-2)] hover:border-[var(--accent)]"
                            title="Insert {{prev.output}} token"
                          >
                            +{"{{prev.output}}"}
                          </button>
                          <button
                            type="button"
                            onClick={() => setWfNodes((prev) => prev.filter((_, i) => i !== idx))}
                            className="p-1 rounded hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                            title="Remove step"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>

                      <textarea
                        rows={2}
                        value={getNodePrimaryValue(node)}
                        onChange={(e) => updateNodePrimaryValue(idx, e.target.value)}
                        placeholder="Command, prompt, URL, or code for this step..."
                        className="w-full p-2.5 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11.5px] outline-none focus:border-[var(--accent)]"
                      />

                      {runStep?.output_preview && (
                        <pre className="p-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[10.5px] text-[var(--text-secondary)] whitespace-pre-wrap max-h-28 overflow-y-auto">
                          {runStep.output_preview}
                        </pre>
                      )}
                    </div>
                    {idx < wfNodes.length - 1 && (
                      <ArrowDown className="w-4 h-4 my-1 text-[var(--text-muted)]" />
                    )}
                  </div>
                );
              })}
            </div>

            {/* + Add Step Bar */}
            <div className="flex flex-wrap items-center gap-1.5 pt-1">
              <span className="text-[11px] font-medium text-[var(--text-muted)] mr-1">+ Add Step:</span>
              {NODE_KINDS.map((nk) => (
                <button
                  key={nk.id}
                  type="button"
                  onClick={() => addWorkflowNode(nk.id)}
                  className="px-2.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--accent)] text-[11px] font-medium transition"
                >
                  + {nk.label}
                </button>
              ))}
            </div>

            {workflowRuns.length > 0 && (
              <div className="pt-3 border-t border-[var(--border-subtle)] space-y-1.5">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Recent Pipeline Runs ({workflowRuns.length})
                </div>
                {workflowRuns.slice(0, 5).map((r, i) => (
                  <button
                    key={String(r.run_id ?? r.id ?? i)}
                    type="button"
                    onClick={() => setActiveWfRun(r)}
                    className="w-full px-3 py-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--accent)] flex items-center justify-between text-left"
                  >
                    <span className="font-medium truncate">{r.workflow_name || r.workflow_id}</span>
                    <span className="font-mono text-[10.5px] text-[var(--accent)]">{r.status}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* APP STUDIO (PERSISTENT GENERATIVE MINI-APPS) */}
      {tab === "apps" && <AppStudioPanel />}

      {/* FORGED TOOLS (LIVE HOT-LOADED PYTHON TOOLS) */}
      {tab === "forge" && (
        <div className="flex-1 flex min-h-0">
          <div className="w-72 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col">
            <div className="p-2.5 border-b border-[var(--border-subtle)]">
              <button
                type="button"
                onClick={() => {
                  setForgeErr(null);
                  setForgeModalOpen(true);
                }}
                className="w-full h-8 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center justify-center gap-1.5 hover:opacity-90"
              >
                <Plus className="w-3.5 h-3.5" /> Forge Tool
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-2 space-y-1">
              {forgedTools.map((ft) => (
                <button
                  key={ft.name}
                  type="button"
                  onClick={() => {
                    setSelectedForgeName(ft.name);
                    setForgeTestOut(null);
                  }}
                  className={`w-full p-2.5 rounded-lg text-left transition space-y-0.5 ${
                    selectedForgeName === ft.name
                      ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                      : "hover:bg-[var(--bg-hover)]"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-xs font-semibold text-[var(--text-primary)] truncate">{ft.name}</span>
                    <span
                      className={`w-2 h-2 rounded-full shrink-0 ${
                        ft.enabled ? "bg-[var(--ok)]" : "bg-[var(--text-muted)]"
                      }`}
                    />
                  </div>
                  <div className="text-[10.5px] text-[var(--text-muted)] truncate">{ft.description}</div>
                  <div className="text-[10px] font-mono text-[var(--text-muted)]">
                    {ft.call_count ?? 0} calls • {ft.avg_ms ?? 0}ms avg
                  </div>
                </button>
              ))}
              {forgedTools.length === 0 && (
                <div className="p-5 text-center text-[11px] text-[var(--text-muted)]">
                  No forged tools yet. Click Forge Tool to hot-load a permanent Python tool live.
                </div>
              )}
            </div>
          </div>

          <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
            {!forgedDetail ? (
              <div className="h-full flex items-center justify-center text-[var(--text-muted)]">
                Select or forge a live Python tool to inspect source code, run tests, or toggle activation.
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-[var(--border-subtle)]">
                  <div>
                    <h3 className="font-mono text-sm font-semibold text-[var(--text-primary)]">{forgedDetail.name}</h3>
                    <p className="text-[var(--text-secondary)] mt-0.5">{forgedDetail.description}</p>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() =>
                        void api.testForgedTool(forgedDetail.name).then((r) => {
                          setForgeTestOut(r.ok ? "Self-test passed!" : JSON.stringify(r.result || r));
                        })
                      }
                      className="px-3 py-1.5 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-semibold inline-flex items-center gap-1"
                    >
                      <Play className="w-3.5 h-3.5" /> Test Tool
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        void api.toggleForgedTool(forgedDetail.name, !forgedDetail.enabled).then(() => refreshForgedTools())
                      }
                      className="px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] font-medium"
                    >
                      {forgedDetail.enabled ? "Disable" : "Enable"}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        void api.deleteForgedTool(forgedDetail.name).then(() => {
                          setSelectedForgeName(null);
                          setForgedDetail(null);
                          return refreshForgedTools();
                        })
                      }
                      className="p-1.5 rounded-lg text-[var(--danger)] hover:bg-[var(--danger)]/15"
                      title="Delete forged tool"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>

                {forgeTestOut && (
                  <div className="px-3 py-2 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] font-mono text-[11px]">
                    {forgeTestOut}
                  </div>
                )}

                <pre className="p-4 rounded-xl bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[12px] leading-relaxed overflow-x-auto select-text">
                  {forgedDetail.code || "# Source code loaded on demand"}
                </pre>
              </>
            )}
          </div>
        </div>
      )}

      {/* Forge New Tool Modal */}
      {forgeModalOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="Forge New Python Tool"
          onClick={() => setForgeModalOpen(false)}
        >
          <div className="w-full max-w-xl rounded-2xl glass-modal p-5 space-y-3 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold inline-flex items-center gap-1.5">
                <Hammer className="w-4 h-4 text-[var(--accent)]" />
                Forge New Live Python Tool
              </h3>
              <button type="button" onClick={() => setForgeModalOpen(false)}>
                <X className="w-4 h-4" />
              </button>
            </div>
            {forgeErr && (
              <div className="px-3 py-2 rounded-lg bg-[var(--danger)]/15 text-[var(--danger)] font-mono text-[11px]">
                {forgeErr}
              </div>
            )}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <input
                value={newToolName}
                onChange={(e) => setNewToolName(e.target.value)}
                placeholder="snake_case_name (e.g. text_stats)"
                className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
              />
              <input
                value={newToolDesc}
                onChange={(e) => setNewToolDesc(e.target.value)}
                placeholder="Short tool description"
                className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
              />
            </div>
            <textarea
              rows={8}
              value={newToolCode}
              onChange={(e) => setNewToolCode(e.target.value)}
              spellCheck={false}
              className="w-full p-3 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11.5px] outline-none focus:border-[var(--accent)]"
            />
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setForgeModalOpen(false)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                disabled={forgingBusy || !newToolName.trim() || !newToolCode.trim()}
                onClick={() => void submitForgeTool()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40 inline-flex items-center gap-1.5"
              >
                {forgingBusy && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                Test &amp; Hot-Load
              </button>
            </div>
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
