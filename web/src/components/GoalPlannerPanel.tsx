import { useEffect, useState } from "react";
import { CheckCircle2, FastForward, ListChecks, Loader2, Play, Plus, RotateCcw, Trash2, X } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";

export function GoalPlannerPanel() {
  const plans = useWorkbenchStore((s) => s.goalPlans);
  const refreshGoalPlans = useWorkbenchStore((s) => s.refreshGoalPlans);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [goalDraft, setGoalDraft] = useState("");
  const [executing, setExecuting] = useState(false);

  useEffect(() => {
    void refreshGoalPlans();
  }, [refreshGoalPlans]);

  const selected = plans.find((p) => p.id === selectedId) || plans[0] || null;

  const createNewPlan = async () => {
    if (!goalDraft.trim()) return;
    const res = await api.createPlan({
      goal: goalDraft.trim(),
      title: titleDraft.trim() || undefined,
      workspace_path: activeWorkspace || "",
    });
    setModalOpen(false);
    setTitleDraft("");
    setGoalDraft("");
    if (res.plan?.id) setSelectedId(res.plan.id);
    await refreshGoalPlans();
  };

  const runPlan = async (pid: string) => {
    setExecuting(true);
    try {
      await api.executePlan(pid, 3);
      await refreshGoalPlans();
    } finally {
      setExecuting(false);
    }
  };

  return (
    <div className="flex-1 flex min-h-0">
      {/* Left Plan List */}
      <div className="w-80 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col">
        <div className="p-2.5 border-b border-[var(--border-subtle)]">
          <button
            type="button"
            onClick={() => setModalOpen(true)}
            className="w-full h-8 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center justify-center gap-1.5"
          >
            <Plus className="w-3.5 h-3.5" /> New Goal Plan
          </button>
        </div>
        <div className="flex-1 overflow-y-auto p-2 space-y-1.5">
          {plans.map((p) => (
            <button
              key={p.id}
              type="button"
              onClick={() => setSelectedId(p.id)}
              className={`w-full p-3 rounded-xl text-left transition space-y-1 ${
                selected?.id === p.id
                  ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                  : "hover:bg-[var(--bg-hover)]"
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-semibold text-[var(--text-primary)] truncate">{p.title || p.goal}</span>
                <span className="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
                  {p.status}
                </span>
              </div>
              <div className="text-[10.5px] text-[var(--text-muted)]">
                {(p.milestones || []).length} milestones
              </div>
            </button>
          ))}
          {plans.length === 0 && (
            <div className="p-6 text-center text-xs text-[var(--text-muted)]">
              No hierarchical Goal Plans yet.
            </div>
          )}
        </div>
      </div>

      {/* Right Milestone -> Task Stepper */}
      <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
        {!selected ? (
          <div className="h-full flex flex-col items-center justify-center text-[var(--text-muted)] gap-2">
            <ListChecks className="w-7 h-7 opacity-40" />
            <span>Create or select a Goal Plan to inspect milestones and DAG task execution.</span>
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-start justify-between gap-3 pb-3 border-b border-[var(--border-subtle)]">
              <div className="min-w-0 space-y-1">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">{selected.title || selected.goal}</h3>
                <p className="text-[var(--text-secondary)]">{selected.goal}</p>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={executing}
                  onClick={() => void runPlan(selected.id)}
                  className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
                >
                  {executing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                  Execute Plan
                </button>
                <button
                  type="button"
                  onClick={() =>
                    void api.deletePlan(selected.id).then(() => {
                      setSelectedId(null);
                      return refreshGoalPlans();
                    })
                  }
                  className="p-1.5 rounded-lg text-[var(--danger)] hover:bg-[var(--danger)]/15"
                  title="Delete Plan"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>

            <div className="space-y-4">
              {(selected.milestones || []).map((ms, mIdx) => (
                <div key={ms.id || mIdx} className="p-4 rounded-2xl glass-card space-y-3">
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="font-semibold text-[var(--text-primary)]">
                        M{mIdx + 1}: {ms.title}
                      </div>
                      {ms.acceptance_criteria && (
                        <div className="text-[11px] text-[var(--text-muted)]">{ms.acceptance_criteria}</div>
                      )}
                    </div>
                    <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-[var(--bg-base)] border border-[var(--border-subtle)]">
                      {ms.status || "pending"}
                    </span>
                  </div>

                  <div className="space-y-2">
                    {(ms.tasks || []).map((tk) => (
                      <div
                        key={tk.id}
                        className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-3"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex items-center gap-2 flex-wrap">
                            <span className="font-mono text-[10px] text-[var(--accent)]">{tk.id}</span>
                            <span className="font-semibold text-[var(--text-primary)]">{tk.title}</span>
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] font-mono ${
                                tk.status === "completed"
                                  ? "bg-[var(--ok)]/15 text-[var(--ok)]"
                                  : tk.status === "failed"
                                  ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                                  : "bg-[var(--accent-soft)] text-[var(--accent)]"
                              }`}
                            >
                              {tk.status}
                            </span>
                            {tk.depends_on && tk.depends_on.length > 0 && (
                              <span className="text-[10px] font-mono text-[var(--text-muted)]">
                                deps: {tk.depends_on.join(", ")}
                              </span>
                            )}
                          </div>
                          {tk.output_preview && (
                            <div className="text-[11px] text-[var(--text-secondary)]">{tk.output_preview}</div>
                          )}
                        </div>
                        <div className="flex items-center gap-1 shrink-0">
                          <button
                            type="button"
                            onClick={() => void api.planTaskAction(selected.id, tk.id, "complete").then(() => refreshGoalPlans())}
                            title="Mark Completed"
                            className="p-1 rounded hover:bg-[var(--ok)]/15 text-[var(--ok)]"
                          >
                            <CheckCircle2 className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => void api.planTaskAction(selected.id, tk.id, "retry").then(() => refreshGoalPlans())}
                            title="Retry Task"
                            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--accent)]"
                          >
                            <RotateCcw className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => void api.planTaskAction(selected.id, tk.id, "skip").then(() => refreshGoalPlans())}
                            title="Skip Task"
                            className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                          >
                            <FastForward className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </>
        )}
      </div>

      {/* New Goal Plan Modal */}
      {modalOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="New Goal Plan"
          onClick={() => setModalOpen(false)}
        >
          <div className="w-full max-w-md rounded-2xl glass-modal p-5 space-y-3 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <span className="text-sm font-semibold">Create Hierarchical Goal Plan</span>
              <button type="button" onClick={() => setModalOpen(false)}>
                <X className="w-4 h-4" />
              </button>
            </div>
            <input
              value={titleDraft}
              onChange={(e) => setTitleDraft(e.target.value)}
              placeholder="Plan title (optional)"
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <textarea
              autoFocus
              rows={3}
              value={goalDraft}
              onChange={(e) => setGoalDraft(e.target.value)}
              placeholder="Describe the end-to-end engineering or research goal..."
              className="w-full p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
            />
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setModalOpen(false)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                disabled={!goalDraft.trim()}
                onClick={() => void createNewPlan()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40"
              >
                Decompose Plan
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
