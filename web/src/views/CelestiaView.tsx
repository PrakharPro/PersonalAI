import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CheckCircle2,
  Crown,
  Dna,
  Eye,
  GitFork,
  Infinity as InfinityIcon,
  Loader2,
  MessageSquare,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Swords,
  X,
} from "lucide-react";
import { api } from "../api";
import { ConclaveChroniclePanel } from "../components/ConclaveChroniclePanel";
import { EntityMedallion, resolveEntityVisual } from "../components/EntityVisuals";
import { MarkdownRenderer } from "../components/MarkdownRenderer";
import { OuroborosPanel } from "../components/OuroborosPanel";
import { ShadesThronePanel } from "../components/ShadesThronePanel";
import { useWorkbenchStore } from "../store";
import type {
  ArenaRunResult,
  CelestiaTab,
  CelestiaTreeNode,
  CelestiaTreeRun,
  EvolverStatus,
  ForesightPrediction,
  ForesightWeight,
} from "../types";

export function CelestiaView() {
  const tab = useWorkbenchStore((s) => s.celestiaTab);
  const setTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const activeThreadId = useWorkbenchStore((s) => s.runtime.active_thread_id);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const setNav = useWorkbenchStore((s) => s.setNav);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);

  // 1. Tree of Thought state
  const [totProblem, setTotProblem] = useState("");
  const [totBranches, setTotBranches] = useState(3);
  const [totVerify, setTotVerify] = useState(true);
  const [totRunning, setTotRunning] = useState(false);
  const [totRuns, setTotRuns] = useState<CelestiaTreeRun[]>([]);
  const [activeTree, setActiveTree] = useState<CelestiaTreeRun | null>(null);
  const [selectedNode, setSelectedNode] = useState<CelestiaTreeNode | null>(null);

  // 2. Neural Foresight state
  const [predictions, setPredictions] = useState<ForesightPrediction[]>([]);
  const [weights, setWeights] = useState<ForesightWeight[]>([]);
  const [foresightLoading, setForesightLoading] = useState(false);

  // 3. Evolution Lab state
  const [evolver, setEvolver] = useState<EvolverStatus>({
    champions: [],
    lineage_by_domain: {},
    recent_runs: [],
    total_generations: 0,
  });
  const [evolvingDomain, setEvolvingDomain] = useState<string | null>(null);

  // 4. Red/Blue Arena state
  const [arenaTarget, setArenaTarget] = useState("");
  const [arenaKind, setArenaKind] = useState<"code" | "architecture" | "claim">("architecture");
  const [arenaTestCode, setArenaTestCode] = useState("");
  const [arenaRunning, setArenaRunning] = useState(false);
  const [arenaRuns, setArenaRuns] = useState<ArenaRunResult[]>([]);
  const [activeArena, setActiveArena] = useState<ArenaRunResult | null>(null);

  const loadTotHistory = useCallback(async () => {
    try {
      const res = await api.celestiaHistory(15);
      const list = res.runs || [];
      setTotRuns(list);
      if (list.length > 0 && !activeTree) {
        setActiveTree(list[0]);
        setSelectedNode(list[0].nodes?.[0] || null);
      }
    } catch {
      // ignore
    }
  }, [activeTree]);

  const loadForesight = useCallback(async () => {
    setForesightLoading(true);
    try {
      const res = await api.celestiaForesight(activeWorkspace, 6);
      setPredictions(res.predictions || []);
      setWeights(res.weights || []);
    } catch {
      // ignore
    } finally {
      setForesightLoading(false);
    }
  }, [activeWorkspace]);

  const loadEvolver = useCallback(async () => {
    try {
      const res = await api.celestiaEvolverStatus();
      setEvolver({
        champions: res.champions || [],
        lineage_by_domain: res.lineage_by_domain || {},
        recent_runs: res.recent_runs || [],
        total_generations: res.total_generations || 0,
      });
    } catch {
      // ignore
    }
  }, []);

  const loadArenaHistory = useCallback(async () => {
    try {
      const res = await api.celestiaArenaHistory(15);
      const list = res.runs || [];
      setArenaRuns(list);
      if (list.length > 0 && !activeArena) {
        setActiveArena(list[0]);
      }
    } catch {
      // ignore
    }
  }, [activeArena]);

  useEffect(() => {
    if (tab === "tot") void loadTotHistory();
    else if (tab === "foresight") void loadForesight();
    else if (tab === "evolver") void loadEvolver();
    else if (tab === "arena") void loadArenaHistory();
  }, [tab, loadTotHistory, loadForesight, loadEvolver, loadArenaHistory]);

  const runTreeOfThought = async () => {
    if (!totProblem.trim() || totRunning) return;
    setTotRunning(true);
    try {
      const res = await api.celestiaReason({
        problem: totProblem.trim(),
        branches: totBranches,
        depth: 2,
        verify_code: totVerify,
        workspace: activeWorkspace || undefined,
        thread_id: activeThreadId || "default",
      });
      if (res.result) {
        setActiveTree(res.result);
        setSelectedNode(
          res.result.nodes?.find((n) => n.id === res.result.winner_id) || res.result.nodes?.[0] || null
        );
      }
      await loadTotHistory();
    } finally {
      setTotRunning(false);
    }
  };

  const handleForesightAction = async (pred: ForesightPrediction, accepted: boolean) => {
    try {
      const res = await api.celestiaForesightFeedback({
        prediction_id: pred.id,
        action_kind: pred.action_kind,
        accepted,
      });
      if (Array.isArray(res.weights)) setWeights(res.weights);
    } catch {
      // ignore
    }
    if (accepted) {
      if (pred.prompt_payload) {
        injectComposerPrompt(pred.prompt_payload);
      } else if (pred.route_hint === "memory") {
        setNav("memory");
      } else if (pred.route_hint === "runs") {
        setNav("runs");
      }
    } else {
      setPredictions((prev) => prev.filter((p) => p.id !== pred.id));
    }
  };

  const evolveDomain = async (domain: string) => {
    setEvolvingDomain(domain);
    try {
      const res = await api.celestiaEvolverEvolve(domain);
      if (res.status) setEvolver(res.status);
      else await loadEvolver();
    } finally {
      setEvolvingDomain(null);
    }
  };

  const rollbackDomain = async (domain: string) => {
    setEvolvingDomain(domain);
    try {
      const res = await api.celestiaEvolverRollback(domain);
      if (res.status) setEvolver(res.status);
      else await loadEvolver();
    } finally {
      setEvolvingDomain(null);
    }
  };

  const runArena = async () => {
    if (!arenaTarget.trim() || arenaRunning) return;
    setArenaRunning(true);
    try {
      const res = await api.celestiaArenaRun({
        target: arenaTarget.trim(),
        kind: arenaKind,
        test_code: arenaTestCode,
        thread_id: activeThreadId || "default",
      });
      if (res.result) setActiveArena(res.result);
      await loadArenaHistory();
    } finally {
      setArenaRunning(false);
    }
  };

  // Layout for Tree of Thought SVG
  const treeSvgNodes = useMemo(() => {
    const nodes = activeTree?.nodes || [];
    if (nodes.length === 0) return [];
    const byDepth = new Map<number, CelestiaTreeNode[]>();
    nodes.forEach((n, idx) => {
      const d = typeof n.depth === "number" ? n.depth : idx === 0 ? 0 : 1;
      const arr = byDepth.get(d) || [];
      arr.push(n);
      byDepth.set(d, arr);
    });
    const depths = Array.from(byDepth.keys()).sort((a, b) => a - b);
    const placed: Array<{ node: CelestiaTreeNode; x: number; y: number }> = [];
    depths.forEach((d, rowIdx) => {
      const row = byDepth.get(d) || [];
      const y = 62 + rowIdx * 110;
      const span = 640;
      row.forEach((n, i) => {
        const x = row.length === 1 ? 360 : 80 + (i / (row.length - 1)) * (span - 80);
        placed.push({ node: n, x, y });
      });
    });
    return placed;
  }, [activeTree]);

  // Fitness curve points across all domains
  const fitnessCurvePoints = useMemo(() => {
    const all: number[] = [];
    Object.values(evolver.lineage_by_domain || {}).forEach((list) => {
      list.forEach((g) => all.push(Number(g.fitness_score || 0)));
    });
    if (all.length === 0) {
      evolver.champions.forEach((c) => all.push(Number(c.fitness_score || 0)));
    }
    if (all.length < 2) return "";
    const maxV = Math.max(100, ...all);
    const minV = Math.min(0, ...all);
    const range = Math.max(1, maxV - minV);
    return all
      .map((v, i) => {
        const x = 16 + (i / Math.max(1, all.length - 1)) * 428;
        const y = 96 - ((v - minV) / range) * 80;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
  }, [evolver]);

  const tabs: Array<{ id: CelestiaTab; label: string; icon: typeof Sparkles }> = [
    { id: "throne", label: "Throne & Shades", icon: Crown },
    { id: "conclaves", label: "Conclaves & Logs", icon: MessageSquare },
    { id: "tot", label: "Tree of Thought", icon: GitFork },
    { id: "foresight", label: "Neural Foresight", icon: Eye },
    { id: "evolver", label: "Evolution Lab", icon: Dna },
    { id: "arena", label: "Red/Blue Arena", icon: Swords },
    { id: "ouroboros", label: "Ouroboros", icon: InfinityIcon },
  ];

  const RULING_SHADE_BY_TAB: Partial<Record<CelestiaTab, { entityId: string; summonAlias?: string; note: string }>> = {
    tot: { entityId: "reason", summonAlias: "@logos ", note: "Tree-of-Thought reasoning domain" },
    foresight: { entityId: "time", summonAlias: "@istaroth ", note: "Temporal foresight & trajectory domain" },
    evolver: { entityId: "life", summonAlias: "@naberius ", note: "Prompt evolution & synthesis domain" },
    arena: { entityId: "death", summonAlias: "@ronova ", note: "Adversarial stress-test & reliability domain" },
    ouroboros: { entityId: "heavenly_principles", summonAlias: "/decree ", note: "Self-sustaining metabolism under Throne oversight" },
  };

  const rulingBanner = RULING_SHADE_BY_TAB[tab];
  const rulingMeta = rulingBanner ? resolveEntityVisual(rulingBanner.entityId) : null;

  const openTreeReportInCanvas = () => {
    if (!activeTree) return;
    setNav("chat");
    openArtifact(
      {
        id: `celestia:${activeTree.run_id}`,
        kind: activeTree.html_report ? "html" : "markdown",
        title: `Celestia Tree: ${activeTree.problem.slice(0, 36)}`,
        language: activeTree.html_report ? "html" : "markdown",
        file_path: "",
        content: activeTree.html_report || activeTree.synthesis_md || "",
      },
      "preview"
    );
  };

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Celestia Ethereal Header */}
      <div className="px-5 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-2.5">
          <Crown className="w-4 h-4 text-amber-400" />
          <h2 className="text-sm font-semibold tracking-tight text-[var(--text-primary)]">
            Celestia Neural Cockpit
          </h2>
          <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-amber-500/15 text-amber-300 border border-amber-400/25">
            CELESTIA
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-0.5 p-0.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          {tabs.map((t, idx) => {
            const Icon = t.icon;
            const active = tab === t.id;
            return (
              <div key={t.id} className="inline-flex items-center">
                {idx === 2 && <span aria-hidden="true" className="w-px h-4 mx-1 bg-[var(--border-subtle)]" />}
                <button
                  type="button"
                  onClick={() => setTab(t.id)}
                  className={`px-2.5 py-1.5 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition ${
                    active
                      ? "bg-[var(--bg-elevated)] text-amber-300 shadow-sm ring-1 ring-amber-400/30"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  }`}
                >
                  <Icon className="w-3.5 h-3.5" />
                  {t.label}
                </button>
              </div>
            );
          })}
        </div>
      </div>

      {/* 0. THRONE OF CELESTIA & FIVE SHADES */}
      {tab === "throne" && (
        <div className="flex-1 overflow-y-auto p-5">
          <ShadesThronePanel />
        </div>
      )}

      {/* 0b. CONCLAVES & CHRONICLE */}
      {tab === "conclaves" && (
        <div className="flex-1 overflow-y-auto p-5">
          <ConclaveChroniclePanel />
        </div>
      )}

      {/* Ruling Shade Medallion Banner for existing lab tabs */}
      {rulingBanner && rulingMeta && (
        <div className="px-5 pt-3 shrink-0">
          <div
            className="px-3.5 py-2 rounded-xl border bg-[#0b0c12]/90 flex flex-wrap items-center justify-between gap-2 text-xs"
            style={{ borderColor: `${rulingMeta.accent}40` }}
          >
            <div className="flex items-center gap-2.5">
              <EntityMedallion entityId={rulingBanner.entityId} size="sm" />
              <div>
                <span className="font-semibold" style={{ color: rulingMeta.accent }}>
                  Governed by {rulingMeta.name}
                </span>
                <span className="text-[var(--text-muted)]"> • {rulingMeta.title} — {rulingBanner.note}</span>
              </div>
            </div>
            <div className="flex items-center gap-1.5">
              {rulingBanner.summonAlias && (
                <button
                  type="button"
                  onClick={() => injectComposerPrompt(rulingBanner.summonAlias!)}
                  className="px-2.5 py-1 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[11px]"
                >
                  Summon {rulingBanner.summonAlias.trim()}
                </button>
              )}
              <button
                type="button"
                onClick={() => openCelestiaTab("throne", rulingBanner.entityId === "heavenly_principles" ? "" : rulingBanner.entityId)}
                className="px-2.5 py-1 rounded-lg bg-amber-500/15 hover:bg-amber-500/25 border border-amber-400/35 text-amber-200 text-[11px]"
              >
                View on Throne
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 5. OUROBOROS VITALITY COCKPIT */}
      {tab === "ouroboros" && <OuroborosPanel />}

      {/* 1. TREE OF THOUGHT */}
      {tab === "tot" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          <div className="p-4 rounded-2xl glass-card space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <input
                value={totProblem}
                onChange={(e) => setTotProblem(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void runTreeOfThought();
                }}
                placeholder="Enter a complex architecture, algorithm, or debugging problem for Tree-of-Thought search..."
                aria-label="Celestia reasoning problem"
                className="flex-1 min-w-[240px] px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-amber-400"
              />
              <select
                aria-label="Branches"
                value={totBranches}
                onChange={(e) => setTotBranches(Number(e.target.value))}
                className="px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)]"
              >
                <option value={2}>2 Branches</option>
                <option value={3}>3 Branches</option>
                <option value={4}>4 Branches</option>
              </select>
              <label className="inline-flex items-center gap-1.5 px-2 text-[11px] text-[var(--text-secondary)]">
                <input type="checkbox" checked={totVerify} onChange={(e) => setTotVerify(e.target.checked)} />
                Verify Code
              </label>
              <button
                type="button"
                disabled={totRunning || !totProblem.trim()}
                onClick={() => void runTreeOfThought()}
                className="px-4 py-2 rounded-lg bg-gradient-to-r from-violet-500 to-amber-500 text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
              >
                {totRunning ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Sparkles className="w-3.5 h-3.5" />}
                Explore Tree
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            {/* SVG Reasoning Tree */}
            <div className="lg:col-span-2 p-4 rounded-2xl glass-card space-y-3">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                  <GitFork className="w-3.5 h-3.5 text-amber-400" />
                  Branching Reasoning Tree
                  {activeTree?.confidence !== undefined && (
                    <span className="px-2 py-0.5 rounded-full font-mono text-[10px] bg-emerald-500/15 text-emerald-400">
                      Confidence {activeTree.confidence}%
                    </span>
                  )}
                </span>
                {activeTree && (
                  <button
                    type="button"
                    onClick={openTreeReportInCanvas}
                    className="px-2.5 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-semibold text-[11px]"
                  >
                    Open Report in Canvas
                  </button>
                )}
              </div>

              <div className="rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)] p-3 min-h-[260px] flex items-center justify-center">
                {treeSvgNodes.length === 0 ? (
                  <div className="text-[var(--text-muted)] text-center">
                    Launch a Tree-of-Thought exploration above to visualize orthogonal hypotheses, pruning, and live verification.
                  </div>
                ) : (
                  <svg
                    viewBox="0 0 720 280"
                    aria-label="Celestia Branching Reasoning Tree"
                    className="w-full h-[260px]"
                  >
                    {treeSvgNodes.map((pt, i) => {
                      if (i === 0) return null;
                      const root = treeSvgNodes[0];
                      const parent =
                        treeSvgNodes.find((p) => p.node.id === pt.node.parent_id) || root;
                      return (
                        <line
                          key={`e-${pt.node.id}`}
                          x1={parent.x}
                          y1={parent.y + 22}
                          x2={pt.x}
                          y2={pt.y - 22}
                          stroke={
                            pt.node.id === activeTree?.winner_id
                              ? "#fbbf24"
                              : pt.node.pruned
                              ? "rgba(148,163,184,0.22)"
                              : "rgba(124,108,255,0.55)"
                          }
                          strokeWidth={pt.node.id === activeTree?.winner_id ? 2.5 : 1.5}
                          strokeDasharray={pt.node.pruned ? "4 4" : undefined}
                        />
                      );
                    })}
                    {treeSvgNodes.map(({ node, x, y }) => {
                      const isWinner = node.id === activeTree?.winner_id;
                      const isPruned = Boolean(node.pruned);
                      const isSel = selectedNode?.id === node.id;
                      const stroke = isWinner ? "#34d399" : isPruned ? "#64748b" : "#7c6cff";
                      const fill = isWinner
                        ? "rgba(52,211,153,0.16)"
                        : isPruned
                        ? "rgba(100,116,139,0.12)"
                        : "rgba(124,108,255,0.16)";
                      return (
                        <g
                          key={node.id}
                          className="cursor-pointer"
                          onClick={() => setSelectedNode(node)}
                        >
                          <rect
                            x={x - 78}
                            y={y - 24}
                            width={156}
                            height={48}
                            rx={10}
                            fill={fill}
                            stroke={isSel ? "#fbbf24" : stroke}
                            strokeWidth={isSel ? 2.5 : 1.5}
                          />
                          <text
                            x={x}
                            y={y - 4}
                            textAnchor="middle"
                            fill="var(--text-primary)"
                            fontSize="10.5"
                            fontWeight="600"
                          >
                            {(node.title || node.id).slice(0, 20)}
                          </text>
                          <text
                            x={x}
                            y={y + 13}
                            textAnchor="middle"
                            fill={isWinner ? "#34d399" : isPruned ? "#94a3b8" : "#c4b5fd"}
                            fontSize="9.5"
                            fontFamily="monospace"
                          >
                            {isWinner ? "★ WINNER" : isPruned ? "PRUNED" : "EXPLORED"} • {Math.round(node.score)}
                          </text>
                        </g>
                      );
                    })}
                  </svg>
                )}
              </div>

              {activeTree?.synthesis_md && (
                <div className="p-3.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)]">
                  <MarkdownRenderer content={activeTree.synthesis_md} />
                </div>
              )}
            </div>

            {/* Selected Node Detail + History */}
            <div className="space-y-4">
              <div className="p-4 rounded-2xl glass-card space-y-2">
                <div className="font-semibold text-[var(--text-primary)]">Branch Inspector</div>
                {!selectedNode ? (
                  <div className="text-[11px] text-[var(--text-muted)]">Click any tree branch to inspect scores and verification output.</div>
                ) : (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)]">{selectedNode.title}</span>
                      <span className="font-mono text-[11px] text-amber-300">Score {Math.round(selectedNode.score)}</span>
                    </div>
                    {selectedNode.strategy && (
                      <div className="text-[10.5px] font-mono text-[var(--accent-2)]">{selectedNode.strategy}</div>
                    )}
                    <div className="text-[11.5px] text-[var(--text-secondary)] whitespace-pre-wrap">
                      {selectedNode.proposal || ""}
                    </div>
                    {selectedNode.verification_output && (
                      <pre className="p-2 rounded bg-[var(--code-bg)] font-mono text-[10.5px] text-[var(--ok)] whitespace-pre-wrap">
                        {selectedNode.verification_output}
                      </pre>
                    )}
                  </div>
                )}
              </div>

              {totRuns.length > 0 && (
                <div className="p-4 rounded-2xl glass-card space-y-2">
                  <div className="font-semibold text-[var(--text-primary)]">Recent Trees ({totRuns.length})</div>
                  <div className="space-y-1 max-h-48 overflow-y-auto">
                    {totRuns.map((r) => (
                      <button
                        key={r.run_id}
                        type="button"
                        onClick={() => {
                          setActiveTree(r);
                          setSelectedNode(r.nodes?.[0] || null);
                        }}
                        className="w-full px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] hover:border-amber-400/50 text-left truncate"
                      >
                        {r.problem}
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* 2. NEURAL FORESIGHT */}
      {tab === "foresight" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-semibold text-[var(--text-primary)]">Anticipated Next Actions</h3>
              <p className="text-[11px] text-[var(--text-secondary)]">
                0ms multi-signal intent prediction synthesized from git state, recall errors, open loops, and learned weights.
              </p>
            </div>
            <button
              type="button"
              onClick={() => void loadForesight()}
              className="px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] inline-flex items-center gap-1.5"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${foresightLoading ? "animate-spin" : ""}`} />
              Refresh
            </button>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
            {predictions.map((pred) => {
              const pct = Math.round(Math.max(0, Math.min(1, pred.confidence)) * 100);
              return (
                <div key={pred.id} className="p-4 rounded-2xl glass-card flex flex-col justify-between gap-3">
                  <div className="space-y-2">
                    <div className="flex items-start justify-between gap-2">
                      <div className="font-semibold text-[var(--text-primary)]">{pred.title}</div>
                      <span className="px-2 py-0.5 rounded-full font-mono text-[10.5px] bg-amber-500/15 text-amber-300 shrink-0">
                        {pct}%
                      </span>
                    </div>
                    <p className="text-[11.5px] text-[var(--text-secondary)] leading-relaxed">{pred.rationale}</p>
                    <div className="flex flex-wrap gap-1">
                      {(pred.signals || []).map((sig) => (
                        <span
                          key={sig}
                          className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[10px] text-[var(--accent-2)]"
                        >
                          {sig}
                        </span>
                      ))}
                    </div>
                  </div>
                  <div className="flex items-center justify-end gap-1.5 pt-1 border-t border-[var(--border-subtle)]">
                    <button
                      type="button"
                      onClick={() => void handleForesightAction(pred, false)}
                      className="px-2.5 py-1 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-muted)] inline-flex items-center gap-1"
                    >
                      <X className="w-3 h-3" /> Dismiss
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleForesightAction(pred, true)}
                      className="px-3 py-1 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
                    >
                      <Play className="w-3 h-3" /> Execute
                    </button>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Learned Preference Weights */}
          <div className="p-4 rounded-2xl glass-card space-y-2.5">
            <div className="font-semibold text-[var(--text-primary)]">Learned Personal Preference Weights</div>
            {weights.length === 0 ? (
              <div className="text-[11px] text-[var(--text-muted)]">
                Execute or dismiss predictions above to train your personal anticipation weights.
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                {weights.map((w) => (
                  <div
                    key={w.action_kind}
                    className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1"
                  >
                    <div className="flex items-center justify-between font-mono text-[11px]">
                      <span className="truncate">{w.action_kind}</span>
                      <span className="text-amber-300">{w.weight.toFixed(2)}x</span>
                    </div>
                    <div className="h-1.5 rounded-full bg-[var(--bg-panel)] overflow-hidden">
                      <div
                        className="h-full bg-gradient-to-r from-violet-500 to-amber-400"
                        style={{ width: `${Math.min(100, Math.round((w.weight / 1.8) * 100))}%` }}
                      />
                    </div>
                    <div className="text-[10px] text-[var(--text-muted)] font-mono">
                      +{w.accepted} accepted • -{w.dismissed} dismissed
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 3. EVOLUTION LAB */}
      {tab === "evolver" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-5 text-xs">
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            <div className="lg:col-span-2 grid grid-cols-1 md:grid-cols-2 gap-3">
              {evolver.champions.map((champ) => {
                const busy = evolvingDomain === champ.domain;
                return (
                  <div key={champ.domain} className="p-4 rounded-2xl glass-card flex flex-col justify-between gap-3">
                    <div className="space-y-2">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-sm capitalize text-[var(--text-primary)]">
                          {champ.domain}
                        </span>
                        <span className="px-2 py-0.5 rounded-full font-mono text-[10px] bg-amber-500/15 text-amber-300">
                          Gen {champ.generation} • {Math.round(champ.fitness_score)} pts
                        </span>
                      </div>
                      <div className="h-1.5 rounded-full bg-[var(--bg-base)] overflow-hidden">
                        <div
                          className="h-full bg-gradient-to-r from-violet-500 to-emerald-400"
                          style={{ width: `${Math.min(100, Math.max(8, Math.round(champ.fitness_score)))}%` }}
                        />
                      </div>
                      <p className="text-[11px] text-[var(--text-secondary)] line-clamp-3 font-mono">
                        {champ.prompt_text}
                      </p>
                    </div>
                    <div className="flex items-center justify-between gap-2 pt-2 border-t border-[var(--border-subtle)]">
                      <button
                        type="button"
                        disabled={busy || champ.generation <= 0}
                        onClick={() => void rollbackDomain(champ.domain)}
                        className="px-2.5 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] disabled:opacity-40 inline-flex items-center gap-1"
                      >
                        <RotateCcw className="w-3 h-3" /> Rollback
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void evolveDomain(champ.domain)}
                        className="px-3 py-1 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1 disabled:opacity-50"
                      >
                        {busy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Dna className="w-3 h-3" />}
                        Evolve Domain
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>

            {/* Fitness Progression Curve */}
            <div className="p-4 rounded-2xl glass-card space-y-3 h-fit">
              <div className="font-semibold text-[var(--text-primary)]">Fitness Progression Curve</div>
              <div className="text-[11px] font-mono text-[var(--text-muted)]">
                Total Generations: {evolver.total_generations}
              </div>
              <svg
                viewBox="0 0 460 112"
                aria-label="Prompt Fitness Progression Curve"
                className="w-full h-28 rounded-xl bg-[var(--code-bg)] border border-[var(--border-subtle)]"
              >
                <line x1="16" y1="96" x2="444" y2="96" stroke="rgba(148,163,184,0.2)" strokeWidth="1" />
                {fitnessCurvePoints && (
                  <polyline
                    fill="none"
                    stroke="#fbbf24"
                    strokeWidth="2.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    points={fitnessCurvePoints}
                  />
                )}
              </svg>
            </div>
          </div>
        </div>
      )}

      {/* 4. RED/BLUE ARENA */}
      {tab === "arena" && (
        <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
          <div className="p-4 rounded-2xl glass-card space-y-2.5">
            <div className="flex flex-wrap gap-2">
              <select
                aria-label="Arena target kind"
                value={arenaKind}
                onChange={(e) => setArenaKind(e.target.value as "code" | "architecture" | "claim")}
                className="px-2.5 py-2 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)]"
              >
                <option value="architecture">Architecture</option>
                <option value="code">Code</option>
                <option value="claim">Claim</option>
              </select>
              <input
                value={arenaTarget}
                onChange={(e) => setArenaTarget(e.target.value)}
                placeholder="Describe code, architecture, or claim to adversarially stress-test..."
                aria-label="Arena stress-test target"
                className="flex-1 min-w-[220px] px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-amber-400"
              />
              <button
                type="button"
                disabled={arenaRunning || !arenaTarget.trim()}
                onClick={() => void runArena()}
                className="px-4 py-2 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
              >
                {arenaRunning ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Swords className="w-3.5 h-3.5" />}
                Stress Test
              </button>
            </div>
            <textarea
              rows={2}
              value={arenaTestCode}
              onChange={(e) => setArenaTestCode(e.target.value)}
              placeholder="Optional Python assertion / proof probe (executed in isolated subprocess)..."
              className="w-full p-2.5 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11px] outline-none"
            />
          </div>

          {activeArena ? (
            <div className="space-y-4">
              {/* Chief Judge Verdict Banner */}
              <div className="p-4 rounded-2xl glass-card flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-3">
                  {activeArena.verdict === "HARDENED" ? (
                    <ShieldCheck className="w-6 h-6 text-[var(--ok)]" />
                  ) : (
                    <ShieldAlert className="w-6 h-6 text-[var(--warn)]" />
                  )}
                  <div>
                    <div className="text-sm font-semibold text-[var(--text-primary)]">{activeArena.target}</div>
                    <div className="text-[11px] text-[var(--text-secondary)]">
                      Chief Judge Calibration • {activeArena.kind || "architecture"}
                    </div>
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  <span
                    className={`px-3 py-1 rounded-full font-mono text-xs font-bold ${
                      activeArena.verdict === "HARDENED"
                        ? "bg-emerald-500/15 text-emerald-400"
                        : activeArena.verdict === "VULNERABLE"
                        ? "bg-rose-500/15 text-rose-400"
                        : "bg-amber-500/15 text-amber-300"
                    }`}
                  >
                    {activeArena.verdict}
                  </span>
                  <span className="px-3 py-1 rounded-full font-mono text-xs bg-[var(--bg-base)] border border-[var(--border-subtle)]">
                    Confidence {activeArena.confidence ?? 0}%
                  </span>
                </div>
              </div>

              {/* Blue vs Red Cards */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div className="p-4 rounded-2xl glass-card border-sky-500/30 space-y-2">
                  <div className="font-semibold text-sky-400">Blue-Team Advocate</div>
                  <div className="text-[11.5px] text-[var(--text-secondary)] whitespace-pre-wrap">
                    {activeArena.blue_summary ||
                      (typeof activeArena.blue_team === "string"
                        ? activeArena.blue_team
                        : JSON.stringify(activeArena.blue_team || "Guarantees defended.", null, 2))}
                  </div>
                </div>
                <div className="p-4 rounded-2xl glass-card border-rose-500/30 space-y-2">
                  <div className="font-semibold text-rose-400">Red-Team Stress-Tester</div>
                  <div className="text-[11.5px] text-[var(--text-secondary)] whitespace-pre-wrap">
                    {activeArena.red_summary ||
                      (typeof activeArena.red_team === "string"
                        ? activeArena.red_team
                        : JSON.stringify(activeArena.red_team || "Edge cases probed.", null, 2))}
                  </div>
                </div>
              </div>

              {/* Vulnerabilities & Hardening Patches */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div className="p-4 rounded-2xl glass-card space-y-2">
                  <div className="font-semibold text-[var(--danger)]">
                    Vulnerabilities ({(activeArena.vulnerabilities || []).length})
                  </div>
                  <ul className="space-y-1 text-[11.5px] text-[var(--text-secondary)] list-disc pl-4">
                    {(activeArena.vulnerabilities || []).map((v, i) => (
                      <li key={i}>{v}</li>
                    ))}
                  </ul>
                </div>
                <div className="p-4 rounded-2xl glass-card space-y-2">
                  <div className="font-semibold text-[var(--ok)] inline-flex items-center gap-1.5">
                    <CheckCircle2 className="w-3.5 h-3.5" />
                    Hardening Patches ({(activeArena.hardening_patches || []).length})
                  </div>
                  <ul className="space-y-1 text-[11.5px] text-[var(--text-secondary)] list-disc pl-4">
                    {(activeArena.hardening_patches || []).map((p, i) => (
                      <li key={i}>{p}</li>
                    ))}
                  </ul>
                </div>
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-2xl glass-card text-center text-[var(--text-muted)]">
              Run a Blue vs Red adversarial stress test above to get a calibrated Chief Judge verdict.
            </div>
          )}

          {arenaRuns.length > 1 && (
            <div className="flex flex-wrap gap-1.5">
              {arenaRuns.slice(0, 6).map((r) => (
                <button
                  key={r.run_id}
                  type="button"
                  onClick={() => setActiveArena(r)}
                  className="px-2.5 py-1 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[11px] truncate max-w-[220px]"
                >
                  [{r.verdict}] {r.target}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
