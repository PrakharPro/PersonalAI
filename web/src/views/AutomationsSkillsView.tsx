import { useEffect, useState } from "react";
import { Play, Plus, Trash2 } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

export function AutomationsSkillsView() {
  const { automations, skills, refreshAutomationsAndSkills } = useWorkbenchStore();
  const [autoName, setAutoName] = useState("");
  const [autoTrigger, setAutoTrigger] = useState("cron");
  const [autoExpr, setAutoExpr] = useState("0 9 * * *");
  const [autoPrompt, setAutoPrompt] = useState("");

  const [skillName, setSkillName] = useState("");
  const [skillDesc, setSkillDesc] = useState("");
  const [skillBody, setSkillBody] = useState("");

  useEffect(() => {
    void refreshAutomationsAndSkills();
  }, [refreshAutomationsAndSkills]);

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

  const addSkill = async () => {
    if (!skillName.trim() || !skillBody.trim()) return;
    await api.createSkill({
      name: skillName.trim(),
      description: skillDesc.trim(),
      instructions: skillBody.trim(),
    });
    setSkillName("");
    setSkillDesc("");
    setSkillBody("");
    await refreshAutomationsAndSkills();
  };

  return (
    <div className="flex-1 overflow-y-auto p-6 space-y-8">
      <section className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold">Event &amp; Cron Automations</h2>
          <p className="text-xs text-[var(--text-secondary)]">
            Trigger Kiri automatically on cron schedules, new files, app events, or system thresholds.
          </p>
        </div>

        <div className="p-4 rounded-xl glass-card grid grid-cols-1 md:grid-cols-4 gap-2 text-xs">
          <input
            value={autoName}
            onChange={(e) => setAutoName(e.target.value)}
            placeholder="Automation name"
            className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
          />
          <select
            value={autoTrigger}
            onChange={(e) => setAutoTrigger(e.target.value)}
            className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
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
            className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none font-mono"
          />
          <div className="flex gap-1.5">
            <input
              value={autoPrompt}
              onChange={(e) => setAutoPrompt(e.target.value)}
              placeholder="Prompt for Kiri to execute"
              className="flex-1 px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <button
              onClick={() => void addAutomation()}
              className="px-3 py-2 rounded-lg bg-[var(--accent)] text-white font-medium flex items-center gap-1"
            >
              <Plus className="w-3.5 h-3.5" /> Add
            </button>
          </div>
        </div>

        <div className="space-y-2">
          {automations.map((a) => (
            <div key={a.id} className="p-3 rounded-xl glass-card flex items-center justify-between gap-3 text-xs">
              <div>
                <div className="font-semibold flex items-center gap-2">
                  <span>{a.name}</span>
                  <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px]">
                    {a.trigger_type}
                  </span>
                </div>
                <div className="text-[var(--text-secondary)]">{a.action_prompt}</div>
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => void api.runAutomation(a.id).then(() => refreshAutomationsAndSkills())}
                  className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--ok)]"
                  title="Run Now"
                >
                  <Play className="w-3.5 h-3.5" />
                </button>
                <button
                  onClick={() => void api.deleteAutomation(a.id).then(() => refreshAutomationsAndSkills())}
                  className="p-1.5 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--danger)]"
                  title="Delete"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          ))}
        </div>
      </section>

      <section className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold">Teachable Skills</h2>
          <p className="text-xs text-[var(--text-secondary)]">
            Reusable SOP playbooks stored as Markdown under <code>data/skills/</code>.
          </p>
        </div>

        <div className="p-4 rounded-xl glass-card space-y-2 text-xs">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
            <input
              value={skillName}
              onChange={(e) => setSkillName(e.target.value)}
              placeholder="Skill name (e.g. Deploy Next.js App)"
              className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <input
              value={skillDesc}
              onChange={(e) => setSkillDesc(e.target.value)}
              placeholder="Short description"
              className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
          </div>
          <textarea
            value={skillBody}
            onChange={(e) => setSkillBody(e.target.value)}
            rows={3}
            placeholder="Step-by-step instructions Kiri should follow when this skill applies..."
            className="w-full px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
          />
          <button
            onClick={() => void addSkill()}
            className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-medium inline-flex items-center gap-1"
          >
            <Plus className="w-3.5 h-3.5" /> Save Skill
          </button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {skills.map((sk) => (
            <div key={sk.slug} className="p-3.5 rounded-xl glass-card space-y-1.5 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-sm">{sk.name}</span>
                <button
                  onClick={() => void api.deleteSkill(sk.slug).then(() => refreshAutomationsAndSkills())}
                  className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--danger)]"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
              <div className="text-[var(--text-secondary)]">{sk.description}</div>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
