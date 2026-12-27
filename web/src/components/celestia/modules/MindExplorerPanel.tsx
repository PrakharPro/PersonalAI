import { type FormEvent, useCallback, useEffect, useState } from "react";
import { AlertTriangle, Brain, ChevronDown, ChevronRight, GitBranch, RefreshCw, Search, X } from "lucide-react";

interface EvidenceItem { id: string; polarity: string; weight: number; summary: string; source: string; is_falsifier: boolean; }
interface HypothesisItem {
  id: string; topic: string; statement: string; title: string; confidence: number;
  support_count: number; refute_count: number; status: string; falsification_reason: string; evidence?: EvidenceItem[];
}
interface BeliefGraphResponse {
  ok: boolean; topic: string; total_hypotheses: number; active_count: number;
  supported_count: number; disproven_count: number; leading_hypothesis_id: string | null;
  topics: string[]; hypotheses: HypothesisItem[];
}
interface BlastRadiusResponse {
  ok: boolean; target: string; max_hops: number; cached?: boolean; refresh_pending?: boolean;
  seed_files?: string[]; seed_symbols?: string[];
  affected_files?: Array<{ rel_path: string; reasons: string[] }>;
  affected_callers?: Array<Record<string, unknown>>;
  cochange_partners?: Array<{ seed?: string; rel_path: string; count?: number; score?: number }>;
  risk_score?: number;
}
interface CalibrationDomainStats {
  domain: string; samples: number; brier_score: number; ece: number;
  mean_confidence: number; empirical_accuracy: number; calibration_gap: number;
  overconfidence: number; reliability_ratio: number; is_overconfident: boolean; is_blind_spot: boolean;
}
interface EpistemicCalibrationResponse {
  ok: boolean; source: string; total_samples: number; overall_brier_score: number; overall_ece: number;
  blind_spots: string[]; worst_domain: string | null; domains: Record<string, CalibrationDomainStats>;
  domain?: string; domain_stats?: CalibrationDomainStats; raw_confidence?: number; calibrated_confidence?: number;
}
interface CounterfactualCallsite { file: string; line: number; symbol: string; reason: string; detail: string; }
interface CounterfactualImpactResponse {
  ok: boolean; target_file: string; max_hops: number; risk_score: number; summary: string;
  changed_signatures: string[]; impacted_files: string[]; broken_callsites: CounterfactualCallsite[];
}
interface MctsRunItem {
  gear: string; mode: string; calibrated_confidence: number; branches_evaluated: number;
  nodes_expanded: number; best_score: number; elapsed_ms: number; ts: number;
}
interface MctsProbeResult {
  ok: boolean; gear: string; mode: string; calibrated_confidence: number; best: unknown;
  best_score: number; branches_evaluated: number; nodes_expanded: number; elapsed_ms: number;
}
interface MctsSearchResponse {
  ok: boolean; source: string; gear_filter?: string; total_runs: number;
  gear_counts: Record<string, number>; total_branches_evaluated: number; total_nodes_expanded: number;
  average_elapsed_ms: number; mean_best_score: number; recent_runs: MctsRunItem[]; probe_result?: MctsProbeResult;
}
interface ParetoCandidate {
  id: string; correctness: number; latency_ms: number; memory_kb: number; token_cost: number;
  complexity?: string; speedup?: number;
}
interface ParetoRunItem {
  run_id: string; created_at: number; generations: number; frontier_size: number;
  hypervolume_proxy: number; frontier: ParetoCandidate[];
}
interface ParetoFrontierResponse {
  ok: boolean; source: string; objectives: string[]; min_correctness: number;
  total_runs: number; frontier_size: number; hypervolume_proxy: number;
  best_by_objective: Record<string, { id: string; value: number }>;
  crowding_distances: Array<number | null>; frontier: ParetoCandidate[];
  recent_runs: ParetoRunItem[]; algorithmic_speedup?: number;
}
export interface MindExplorerPanelProps { density?: "comfortable" | "compact"; isCompactStage?: boolean; onClose?: () => void; }
type MindSubTab = "beliefs" | "blast" | "calibration" | "counterfactual" | "mcts" | "pareto";

const GEAR_BADGE: Record<string, string> = {
  reflex: "bg-emerald-500/15 text-emerald-300 border-emerald-400/35",
  parallel_live: "bg-sky-500/15 text-sky-300 border-sky-400/35",
  uct_background: "bg-violet-500/15 text-violet-300 border-violet-400/35",
};

const STATUS_BADGE: Record<string, string> = {
  supported: "bg-emerald-500/15 text-emerald-300 border-emerald-400/35",
  active: "bg-sky-500/15 text-sky-300 border-sky-400/35",
  disproven: "bg-rose-500/15 text-rose-300 border-rose-400/35",
};
function riskTone(score: number): string {
  if (score >= 60) return "text-rose-300 border-rose-400/40 bg-rose-500/15";
  if (score >= 30) return "text-amber-300 border-amber-400/40 bg-amber-500/15";
  return "text-emerald-300 border-emerald-400/35 bg-emerald-500/15";
}

export function MindExplorerPanel({ density = "comfortable", isCompactStage = false, onClose }: MindExplorerPanelProps) {
  const [subTab, setSubTab] = useState<MindSubTab>("beliefs");
  const [topicFilter, setTopicFilter] = useState("");
  const [includeDisproven, setIncludeDisproven] = useState(true);
  const [beliefData, setBeliefData] = useState<BeliefGraphResponse | null>(null);
  const [beliefLoading, setBeliefLoading] = useState(false);
  const [beliefError, setBeliefError] = useState<string | null>(null);
  const [expandedHypIds, setExpandedHypIds] = useState<Record<string, boolean>>({});
  const [targetInput, setTargetInput] = useState("core/web_server_mind_routes.py");
  const [maxHops, setMaxHops] = useState(3);
  const [blastData, setBlastData] = useState<BlastRadiusResponse | null>(null);
  const [blastLoading, setBlastLoading] = useState(false);
  const [blastError, setBlastError] = useState<string | null>(null);
  const [calDomain, setCalDomain] = useState("");
  const [calRawConf, setCalRawConf] = useState("0.85");
  const [calData, setCalData] = useState<EpistemicCalibrationResponse | null>(null);
  const [calLoading, setCalLoading] = useState(false);
  const [calError, setCalError] = useState<string | null>(null);
  const [cfTarget, setCfTarget] = useState("core/web_server_mind_routes.py");
  const [cfMaxHops, setCfMaxHops] = useState(1);
  const [cfSource, setCfSource] = useState("");
  const [cfData, setCfData] = useState<CounterfactualImpactResponse | null>(null);
  const [cfLoading, setCfLoading] = useState(false);
  const [cfFileLoading, setCfFileLoading] = useState(false);
  const [cfError, setCfError] = useState<string | null>(null);
  const [mctsData, setMctsData] = useState<MctsSearchResponse | null>(null);
  const [mctsLoading, setMctsLoading] = useState(false);
  const [mctsError, setMctsError] = useState<string | null>(null);
  const [mctsMode, setMctsMode] = useState<"live" | "background">("live");
  const [mctsConfidence, setMctsConfidence] = useState("0.35");
  const [mctsMaxNodes, setMctsMaxNodes] = useState(10);
  const [mctsGearFilter, setMctsGearFilter] = useState("");
  const [paretoData, setParetoData] = useState<ParetoFrontierResponse | null>(null);
  const [paretoLoading, setParetoLoading] = useState(false);
  const [paretoError, setParetoError] = useState<string | null>(null);
  const [paretoGenerations, setParetoGenerations] = useState(3);
  const [paretoSeed, setParetoSeed] = useState("42");

  const loadBeliefs = useCallback(async (signal?: AbortSignal) => {
    setBeliefLoading(true);
    setBeliefError(null);
    try {
      const params = new URLSearchParams({ include_disproven: includeDisproven ? "true" : "false", include_evidence: "true", limit: "30" });
      if (topicFilter) params.set("topic", topicFilter);
      const res = await fetch(`/api/mind/belief-graph?${params.toString()}`, { signal });
      const json = (await res.json()) as BeliefGraphResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setBeliefData(json);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") setBeliefError((err as Error)?.message || "Failed to load belief graph");
    } finally {
      setBeliefLoading(false);
    }
  }, [topicFilter, includeDisproven]);

  const loadBlastRadius = useCallback(async (target: string, refresh = false, signal?: AbortSignal) => {
    const clean = target.trim();
    if (!clean) return;
    setBlastLoading(true);
    setBlastError(null);
    try {
      const params = new URLSearchParams({ target: clean, max_hops: String(maxHops), limit: "60" });
      if (refresh) params.set("refresh", "true");
      const res = await fetch(`/api/mind/code-graph/blast-radius?${params.toString()}`, { signal });
      const json = (await res.json()) as BlastRadiusResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setBlastData(json);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") setBlastError((err as Error)?.message || "Failed to analyze blast radius");
    } finally {
      setBlastLoading(false);
    }
  }, [maxHops]);

  const loadCalibration = useCallback(async (signal?: AbortSignal) => {
    setCalLoading(true);
    setCalError(null);
    try {
      const params = new URLSearchParams();
      const domainTrim = calDomain.trim();
      const rawTrim = calRawConf.trim();
      if (domainTrim) params.set("domain", domainTrim);
      if (rawTrim) params.set("raw_confidence", rawTrim);
      const qs = params.toString();
      const res = await fetch(qs ? `/api/mind/epistemic-calibration?${qs}` : "/api/mind/epistemic-calibration", { signal });
      const json = (await res.json()) as EpistemicCalibrationResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setCalData(json);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") setCalError((err as Error)?.message || "Failed to load epistemic calibration");
    } finally {
      setCalLoading(false);
    }
  }, [calDomain, calRawConf]);

  const loadCurrentFile = useCallback(async () => {
    const clean = cfTarget.trim();
    if (!clean) return;
    setCfFileLoading(true);
    setCfError(null);
    try {
      const res = await fetch(`/api/workspace/file?path=${encodeURIComponent(clean)}`);
      const json = (await res.json()) as { ok?: boolean; exists?: boolean; content?: string; error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      if (json.exists === false) throw new Error(`File not found: ${clean}`);
      setCfSource(json.content ?? "");
    } catch (err) {
      setCfError((err as Error)?.message || "Failed to load target file");
    } finally {
      setCfFileLoading(false);
    }
  }, [cfTarget]);

  const runCounterfactual = useCallback(async () => {
    const clean = cfTarget.trim();
    if (!clean) return;
    setCfLoading(true);
    setCfError(null);
    try {
      const res = await fetch("/api/mind/counterfactual-impact", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target_file: clean, proposed_source: cfSource, max_hops: cfMaxHops }),
      });
      const json = (await res.json()) as CounterfactualImpactResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setCfData(json);
    } catch (err) {
      setCfError((err as Error)?.message || "Failed to simulate counterfactual impact");
    } finally {
      setCfLoading(false);
    }
  }, [cfTarget, cfSource, cfMaxHops]);

  const handleCounterfactualSubmit = (ev: FormEvent) => {
    ev.preventDefault();
    void runCounterfactual();
  };

  const loadMctsSearch = useCallback(async (probe = false, signal?: AbortSignal) => {
    setMctsLoading(true);
    setMctsError(null);
    try {
      const params = new URLSearchParams({ limit: "12" });
      if (mctsGearFilter && !probe) params.set("gear", mctsGearFilter);
      if (probe) {
        params.set("probe", "true");
        params.set("mode", mctsMode);
        if (mctsConfidence.trim()) params.set("calibrated_confidence", mctsConfidence.trim());
        params.set("max_nodes", String(mctsMaxNodes));
      }
      const res = await fetch(`/api/mind/mcts-search?${params.toString()}`, { signal });
      const json = (await res.json()) as MctsSearchResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setMctsData(json);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") setMctsError((err as Error)?.message || "Failed to load MCTS telemetry");
    } finally {
      setMctsLoading(false);
    }
  }, [mctsGearFilter, mctsMode, mctsConfidence, mctsMaxNodes]);

  const handleMctsProbeSubmit = (ev: FormEvent) => {
    ev.preventDefault();
    void loadMctsSearch(true);
  };

  const loadParetoFrontier = useCallback(async (probe = false, signal?: AbortSignal) => {
    setParetoLoading(true);
    setParetoError(null);
    try {
      const params = new URLSearchParams({ limit: "10" });
      if (probe) {
        params.set("probe", "true");
        params.set("generations", String(paretoGenerations));
        params.set("seed", paretoSeed.trim() || "42");
      }
      const res = await fetch(`/api/mind/pareto-frontier?${params.toString()}`, { signal });
      const json = (await res.json()) as ParetoFrontierResponse & { error?: string };
      if (!res.ok || !json.ok) throw new Error(json.error || `HTTP ${res.status}`);
      setParetoData(json);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") setParetoError((err as Error)?.message || "Failed to load Pareto frontier");
    } finally {
      setParetoLoading(false);
    }
  }, [paretoGenerations, paretoSeed]);

  const handleParetoProbeSubmit = (ev: FormEvent) => {
    ev.preventDefault();
    void loadParetoFrontier(true);
  };

  useEffect(() => {
    const ctrl = new AbortController();
    void loadBeliefs(ctrl.signal);
    return () => ctrl.abort();
  }, [loadBeliefs]);

  useEffect(() => {
    if (subTab !== "calibration") return;
    const ctrl = new AbortController();
    void loadCalibration(ctrl.signal);
    return () => ctrl.abort();
  }, [subTab, loadCalibration]);

  useEffect(() => {
    if (subTab !== "mcts") return;
    const ctrl = new AbortController();
    void loadMctsSearch(false, ctrl.signal);
    return () => ctrl.abort();
  }, [subTab, loadMctsSearch]);

  useEffect(() => {
    if (subTab !== "pareto") return;
    const ctrl = new AbortController();
    void loadParetoFrontier(false, ctrl.signal);
    return () => ctrl.abort();
  }, [subTab, loadParetoFrontier]);

  const handleBlastSubmit = (ev: FormEvent) => {
    ev.preventDefault();
    void loadBlastRadius(targetInput, false);
  };
  const handleRefresh = () => {
    if (subTab === "beliefs") void loadBeliefs();
    else if (subTab === "blast") void loadBlastRadius(targetInput, true);
    else if (subTab === "calibration") void loadCalibration();
    else if (subTab === "counterfactual") void runCounterfactual();
    else if (subTab === "mcts") void loadMctsSearch(false);
    else if (subTab === "pareto") void loadParetoFrontier(false);
  };

  const pad = density === "compact" || isCompactStage ? "p-2.5 gap-2.5" : "p-4 gap-3.5";
  const hypotheses = beliefData?.hypotheses ?? [];
  const affectedFiles = blastData?.affected_files ?? [];
  const cochanges = blastData?.cochange_partners ?? [];
  const riskScore = blastData?.risk_score ?? 0;
  const calDomains = Object.values(calData?.domains ?? {});
  const mctsRuns = [...(mctsData?.recent_runs ?? [])].reverse();
  const mctsGearCounts = mctsData?.gear_counts ?? { reflex: 0, parallel_live: 0, uct_background: 0 };
  const paretoFrontier = paretoData?.frontier ?? [];
  const paretoRuns = paretoData?.recent_runs ?? [];

  return (
    <section
      data-mind-explorer-panel="true"
      className="flex-1 min-h-0 flex flex-col overflow-hidden"
      style={{ backgroundColor: "var(--cel-deck)", color: "var(--cel-text-1)" }}
    >
      <header
        className="px-3.5 py-2 flex flex-wrap items-center justify-between gap-2 shrink-0"
        style={{ backgroundColor: "var(--cel-surface)", borderBottom: "1px solid var(--cel-hairline)" }}
      >
        <div className="flex items-center gap-2 min-w-0">
          <Brain className="w-4 h-4 shrink-0" style={{ color: "var(--cel-cyan)" }} />
          <span className="text-xs font-semibold tracking-wide">Mind Explorer</span>
          <div className="flex items-center rounded-md overflow-hidden border" style={{ borderColor: "var(--cel-hairline)" }}>
            {([["beliefs", "Belief Graph"], ["blast", "Blast Radius"], ["calibration", "Calibration"], ["counterfactual", "Counterfactual"], ["mcts", "MCTS Search"], ["pareto", "Pareto"]] as const).map(([id, label]) => (
              <button key={id} type="button" onClick={() => setSubTab(id)} className="px-2.5 py-1 text-[11px] font-medium transition" style={{ backgroundColor: subTab === id ? "var(--cel-hover)" : "transparent", color: subTab === id ? "var(--cel-cyan)" : "var(--cel-text-2)" }}>
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="flex items-center gap-1">
          <button type="button" onClick={handleRefresh} title="Refresh Mind Explorer" aria-label="Refresh Mind Explorer" className="p-1.5 rounded hover:bg-[var(--cel-hover)]" style={{ color: "var(--cel-text-2)" }}>
            <RefreshCw className={`w-3.5 h-3.5 ${(beliefLoading || blastLoading || calLoading || cfLoading || cfFileLoading || mctsLoading || paretoLoading) ? "animate-spin" : ""}`} />
          </button>
          {onClose && (
            <button type="button" onClick={onClose} title="Close Mind Explorer" aria-label="Close Mind Explorer" className="p-1.5 rounded hover:bg-[var(--cel-hover)]" style={{ color: "var(--cel-text-3)" }}>
              <X className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </header>

      <div className={`flex-1 min-h-0 overflow-y-auto flex flex-col ${pad}`}>
        {subTab === "beliefs" ? (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {([["Total", beliefData?.total_hypotheses ?? 0], ["Supported", beliefData?.supported_count ?? 0], ["Active", beliefData?.active_count ?? 0], ["Disproven", beliefData?.disproven_count ?? 0]] as const).map(([label, val]) => (
                <div key={label} className="rounded-lg border px-2.5 py-1.5" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <div className="text-[10px] uppercase tracking-wider" style={{ color: "var(--cel-text-3)" }}>{label}</div>
                  <div className="text-sm font-semibold font-mono">{val}</div>
                </div>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
              <select value={topicFilter} onChange={(e) => setTopicFilter(e.target.value)} aria-label="Filter hypotheses by topic" className="rounded-md border px-2 py-1 text-[11.5px] outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                <option value="">All topics</option>
                {(beliefData?.topics ?? []).map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
              <label className="inline-flex items-center gap-1.5 cursor-pointer select-none" style={{ color: "var(--cel-text-2)" }}>
                <input type="checkbox" checked={includeDisproven} onChange={(e) => setIncludeDisproven(e.target.checked)} />
                Include disproven
              </label>
            </div>
            {beliefError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{beliefError}
              </div>
            )}
            <div className="space-y-2">
              {hypotheses.length === 0 && !beliefLoading && (
                <div className="rounded-lg border border-dashed p-4 text-center text-xs" style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}>
                  No BeliefGraph hypotheses recorded yet.
                </div>
              )}
              {hypotheses.map((h) => {
                const isOpen = Boolean(expandedHypIds[h.id]);
                const pct = Math.max(0, Math.min(100, Math.round((h.confidence || 0) * 100)));
                const evList = h.evidence ?? [];
                return (
                  <div key={h.id} className="rounded-lg border p-2.5 space-y-1.5" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className={`px-1.5 py-0.5 rounded border text-[9.5px] uppercase font-mono ${STATUS_BADGE[h.status] ?? "bg-white/5 text-[var(--cel-text-2)] border-white/15"}`}>{h.status}</span>
                      <span className="text-[11px] font-mono" style={{ color: "var(--cel-text-3)" }}>{h.topic}</span>
                      <span className="ml-auto text-[11px] font-mono" style={{ color: "var(--cel-cyan)" }}>{pct}%</span>
                    </div>
                    <div className="text-xs font-medium">{h.title || h.statement}</div>
                    <div className="h-1.5 rounded-full overflow-hidden bg-white/10">
                      <div className="h-full transition-all" style={{ width: `${pct}%`, backgroundColor: h.status === "disproven" ? "#fb7185" : h.status === "supported" ? "#34d399" : "var(--cel-cyan)" }} />
                    </div>
                    <div className="flex flex-wrap items-center gap-3 text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
                      <span>+{h.support_count} support</span>
                      <span>-{h.refute_count} refute</span>
                      {evList.length > 0 && (
                        <button type="button" onClick={() => setExpandedHypIds((p) => ({ ...p, [h.id]: !isOpen }))} className="ml-auto inline-flex items-center gap-1 hover:underline" style={{ color: "var(--cel-text-2)" }}>
                          {isOpen ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}{evList.length} evidence
                        </button>
                      )}
                    </div>
                    {h.falsification_reason && <div className="text-[11px] text-rose-300/90">Falsified: {h.falsification_reason}</div>}
                    {isOpen && evList.length > 0 && (
                      <div className="pt-1.5 border-t space-y-1" style={{ borderColor: "var(--cel-hairline)" }}>
                        {evList.map((e) => (
                          <div key={e.id} className="text-[10.5px] flex items-start gap-2" style={{ color: "var(--cel-text-2)" }}>
                            <span className={`font-mono uppercase shrink-0 ${e.polarity === "refute" ? "text-rose-300" : "text-emerald-300"}`}>{e.polarity}</span>
                            <span className="min-w-0 break-words">{e.summary}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </>
        ) : subTab === "blast" ? (
          <>
            <form onSubmit={handleBlastSubmit} className="flex flex-wrap items-center gap-2">
              <div className="relative flex-1 min-w-[180px]">
                <Search className="w-3.5 h-3.5 absolute left-2.5 top-1/2 -translate-y-1/2" style={{ color: "var(--cel-text-3)" }} />
                <input type="text" value={targetInput} onChange={(e) => setTargetInput(e.target.value)} placeholder="Relative path or symbol (e.g. core/web_server_mind_routes.py)" className="w-full pl-8 pr-2.5 py-1.5 rounded-md border text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
              </div>
              <select value={maxHops} onChange={(e) => setMaxHops(Number(e.target.value))} aria-label="Max traversal hops" className="rounded-md border px-2 py-1.5 text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                {[1, 2, 3, 4, 5, 6].map((h) => <option key={h} value={h}>{h} hops</option>)}
              </select>
              <button type="submit" disabled={blastLoading} className="px-3 py-1.5 rounded-md text-xs font-semibold border transition hover:bg-[var(--cel-hover)]" style={{ borderColor: "var(--cel-cyan)", color: "var(--cel-cyan)" }}>
                {blastLoading ? "Scanning..." : "Analyze"}
              </button>
            </form>
            {blastError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{blastError}
              </div>
            )}
            {blastData && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className={`px-2 py-0.5 rounded border font-mono text-[11px] font-semibold ${riskTone(riskScore)}`}>Risk {riskScore.toFixed(1)}</span>
                  <span className="text-[11px]" style={{ color: "var(--cel-text-2)" }}>{affectedFiles.length} affected files · {(blastData.affected_callers ?? []).length} callers · {cochanges.length} co-changes</span>
                  {blastData.cached && <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-white/5" style={{ color: "var(--cel-text-3)" }}>cached</span>}
                </div>
                <div className="space-y-1.5">
                  <div className="text-[10.5px] uppercase tracking-wider font-mono flex items-center gap-1.5" style={{ color: "var(--cel-text-3)" }}>
                    <GitBranch className="w-3 h-3" /> Affected Files (click to pivot)
                  </div>
                  {affectedFiles.length === 0 ? (
                    <div className="text-xs" style={{ color: "var(--cel-text-3)" }}>No downstream affected files found for {blastData.target}.</div>
                  ) : (
                    affectedFiles.map((f) => (
                      <button key={f.rel_path} type="button" onClick={() => { setTargetInput(f.rel_path); void loadBlastRadius(f.rel_path, false); }} className="w-full text-left rounded-lg border px-2.5 py-1.5 flex flex-wrap items-center justify-between gap-2 hover:bg-[var(--cel-hover)] transition" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                        <span className="font-mono text-[11px] break-all">{f.rel_path}</span>
                        <span className="flex items-center gap-1">{(f.reasons ?? []).map((r) => <span key={r} className="px-1.5 py-0.5 rounded bg-white/5 text-[9.5px] font-mono uppercase" style={{ color: "var(--cel-text-2)" }}>{r}</span>)}</span>
                      </button>
                    ))
                  )}
                </div>
              </div>
            )}
          </>
        ) : subTab === "calibration" ? (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {([["Samples", calData?.total_samples ?? 0], ["Brier", (calData?.overall_brier_score ?? 0).toFixed(3)], ["ECE", (calData?.overall_ece ?? 0).toFixed(3)], ["Blind Spots", calData?.blind_spots?.length ?? 0]] as const).map(([label, val]) => (
                <div key={label} className="rounded-lg border px-2.5 py-1.5" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <div className="text-[10px] uppercase tracking-wider" style={{ color: "var(--cel-text-3)" }}>{label}</div>
                  <div className="text-sm font-semibold font-mono">{val}</div>
                </div>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
              <input type="text" value={calDomain} onChange={(e) => setCalDomain(e.target.value)} placeholder="Probe domain (optional)" aria-label="Calibration domain" className="rounded-md border px-2 py-1 text-xs outline-none min-w-[140px]" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
              <input type="number" min="0" max="1" step="0.01" value={calRawConf} onChange={(e) => setCalRawConf(e.target.value)} aria-label="Raw confidence" className="rounded-md border px-2 py-1 text-xs outline-none w-20 font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
              {calData?.calibrated_confidence !== undefined && (
                <span className="font-mono text-[11px]" style={{ color: "var(--cel-cyan)" }}>
                  {calData.raw_confidence?.toFixed(2)} → {calData.calibrated_confidence.toFixed(3)}
                </span>
              )}
              <span className="ml-auto font-mono text-[10px] uppercase" style={{ color: "var(--cel-text-3)" }}>{calData?.source ?? ""}</span>
            </div>
            {calError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{calError}
              </div>
            )}
            <div className="space-y-1.5">
              {calDomains.length === 0 && !calLoading && (
                <div className="rounded-lg border border-dashed p-4 text-center text-xs" style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}>
                  Global calibration stats loaded (0 observations). Record resolved outcomes or enter a domain above to probe confidence shrinkage.
                </div>
              )}
              {calDomains.map((d) => (
                <div key={d.domain} className="rounded-lg border p-2.5 space-y-1" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-xs font-medium">{d.domain}</span>
                    {d.is_blind_spot && <span className="px-1.5 py-0.5 rounded border text-[9.5px] uppercase font-mono bg-rose-500/15 text-rose-300 border-rose-400/35">blind spot</span>}
                    {!d.is_blind_spot && d.is_overconfident && <span className="px-1.5 py-0.5 rounded border text-[9.5px] uppercase font-mono bg-amber-500/15 text-amber-300 border-amber-400/35">overconfident</span>}
                    <span className="ml-auto font-mono text-[11px]" style={{ color: "var(--cel-text-3)" }}>n={d.samples}</span>
                  </div>
                  <div className="flex flex-wrap items-center gap-3 text-[10.5px] font-mono" style={{ color: "var(--cel-text-2)" }}>
                    <span>Brier {d.brier_score.toFixed(3)}</span>
                    <span>ECE {d.ece.toFixed(3)}</span>
                    <span>Conf {d.mean_confidence.toFixed(2)} vs Acc {d.empirical_accuracy.toFixed(2)}</span>
                  </div>
                </div>
              ))}
            </div>
          </>
        ) : subTab === "counterfactual" ? (
          <>
            <form onSubmit={handleCounterfactualSubmit} className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <input type="text" value={cfTarget} onChange={(e) => setCfTarget(e.target.value)} placeholder="Relative .py path" aria-label="Counterfactual target file" className="flex-1 min-w-[180px] px-2.5 py-1.5 rounded-md border text-xs font-mono outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
                <select value={cfMaxHops} onChange={(e) => setCfMaxHops(Number(e.target.value))} aria-label="Counterfactual max hops" className="rounded-md border px-2 py-1.5 text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                  {[1, 2, 3, 4, 5, 6].map((h) => <option key={h} value={h}>{h} hops</option>)}
                </select>
                <button type="button" onClick={() => void loadCurrentFile()} disabled={cfFileLoading || cfLoading} className="px-2.5 py-1.5 rounded-md text-xs font-medium border transition hover:bg-[var(--cel-hover)]" style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}>
                  {cfFileLoading ? "Loading..." : "Load current file"}
                </button>
                <button type="submit" disabled={cfLoading} className="px-3 py-1.5 rounded-md text-xs font-semibold border transition hover:bg-[var(--cel-hover)]" style={{ borderColor: "var(--cel-cyan)", color: "var(--cel-cyan)" }}>
                  {cfLoading ? "Simulating..." : "Simulate"}
                </button>
              </div>
              <textarea value={cfSource} onChange={(e) => setCfSource(e.target.value)} rows={6} placeholder="Paste proposed Python source for target_file..." aria-label="Proposed Python source" className="w-full rounded-md border px-2.5 py-1.5 text-[11px] font-mono outline-none resize-y" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
            </form>
            {cfError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{cfError}
              </div>
            )}
            {cfData && (
              <div className="space-y-2.5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className={`px-2 py-0.5 rounded border font-mono text-[11px] font-semibold ${riskTone(cfData.risk_score * 100)}`}>Risk {cfData.risk_score.toFixed(2)}</span>
                  <span className="text-[11px]" style={{ color: "var(--cel-text-2)" }}>{cfData.summary}</span>
                </div>
                {cfData.changed_signatures.length > 0 && (
                  <div className="text-[10.5px] font-mono" style={{ color: "var(--cel-text-3)" }}>
                    Changed: {cfData.changed_signatures.join(", ")}
                  </div>
                )}
                {cfData.broken_callsites.length > 0 && (
                  <div className="space-y-1">
                    {cfData.broken_callsites.map((c, idx) => (
                      <div key={`${c.file}:${c.line}:${c.symbol}:${idx}`} className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-2.5 py-1.5 text-[11px] space-y-0.5">
                        <div className="font-mono text-rose-200">{c.file}:{c.line} · {c.symbol} [{c.reason}]</div>
                        <div className="text-rose-200/85">{c.detail}</div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </>
        ) : subTab === "mcts" ? (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {([["Total Runs", mctsData?.total_runs ?? 0], ["Branches", mctsData?.total_branches_evaluated ?? 0], ["Nodes Expanded", mctsData?.total_nodes_expanded ?? 0], ["Avg Latency", `${(mctsData?.average_elapsed_ms ?? 0).toFixed(2)} ms`]] as const).map(([label, val]) => (
                <div key={label} className="rounded-lg border px-2.5 py-1.5" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <div className="text-[10px] uppercase tracking-wider" style={{ color: "var(--cel-text-3)" }}>{label}</div>
                  <div className="text-sm font-semibold font-mono">{val}</div>
                </div>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-1.5 text-[10.5px] font-mono">
              {(["", "reflex", "parallel_live", "uct_background"] as const).map((g) => {
                const active = mctsGearFilter === g;
                const count = g ? (mctsGearCounts[g] ?? 0) : (mctsData?.total_runs ?? 0);
                return (
                  <button key={g || "all"} type="button" onClick={() => setMctsGearFilter(g)} className="px-2 py-0.5 rounded border transition" style={{ borderColor: active ? "var(--cel-cyan)" : "var(--cel-hairline)", backgroundColor: active ? "var(--cel-hover)" : "transparent", color: active ? "var(--cel-cyan)" : "var(--cel-text-2)" }}>
                    {g || "all"} ({count})
                  </button>
                );
              })}
            </div>
            <form onSubmit={handleMctsProbeSubmit} className="flex flex-wrap items-center gap-2 text-xs">
              <select value={mctsMode} onChange={(e) => setMctsMode(e.target.value as "live" | "background")} aria-label="MCTS mode" className="rounded-md border px-2 py-1.5 text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                <option value="live">live</option>
                <option value="background">background</option>
              </select>
              <input type="number" min="0" max="1" step="0.05" value={mctsConfidence} onChange={(e) => setMctsConfidence(e.target.value)} aria-label="Calibrated confidence" className="rounded-md border px-2 py-1.5 text-xs outline-none w-20 font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
              <select value={mctsMaxNodes} onChange={(e) => setMctsMaxNodes(Number(e.target.value))} aria-label="MCTS max nodes" className="rounded-md border px-2 py-1.5 text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                {[4, 8, 10, 12].map((n) => <option key={n} value={n}>{n} nodes</option>)}
              </select>
              <button type="submit" disabled={mctsLoading} className="px-3 py-1.5 rounded-md text-xs font-semibold border transition hover:bg-[var(--cel-hover)]" style={{ borderColor: "var(--cel-cyan)", color: "var(--cel-cyan)" }}>
                {mctsLoading ? "Probing..." : "Run 3-Gear Probe"}
              </button>
            </form>
            {mctsError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{mctsError}
              </div>
            )}
            {mctsData?.probe_result && (
              <div className="rounded-lg border p-2.5 space-y-1" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-cyan)" }}>
                <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono">
                  <span className={`px-1.5 py-0.5 rounded border text-[9.5px] uppercase ${GEAR_BADGE[mctsData.probe_result.gear] ?? "bg-white/5 text-[var(--cel-text-2)] border-white/15"}`}>{mctsData.probe_result.gear}</span>
                  <span>best={String(mctsData.probe_result.best)}</span>
                  <span>score={mctsData.probe_result.best_score.toFixed(3)}</span>
                  <span>branches={mctsData.probe_result.branches_evaluated}</span>
                  <span>nodes={mctsData.probe_result.nodes_expanded}</span>
                  <span className="ml-auto" style={{ color: "var(--cel-text-3)" }}>{mctsData.probe_result.elapsed_ms.toFixed(2)} ms</span>
                </div>
              </div>
            )}
            <div className="space-y-1.5">
              {mctsRuns.length === 0 && !mctsLoading && (
                <div className="rounded-lg border border-dashed p-4 text-center text-xs" style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}>
                  No MCTS runs recorded yet. Trigger a 3-gear probe above to populate live telemetry.
                </div>
              )}
              {mctsRuns.map((r, idx) => (
                <div key={`${r.ts}-${idx}`} className="rounded-lg border px-2.5 py-1.5 flex flex-wrap items-center gap-2 text-[11px] font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <span className={`px-1.5 py-0.5 rounded border text-[9.5px] uppercase ${GEAR_BADGE[r.gear] ?? "bg-white/5 text-[var(--cel-text-2)] border-white/15"}`}>{r.gear}</span>
                  <span style={{ color: "var(--cel-text-2)" }}>{r.mode}</span>
                  <span>conf={r.calibrated_confidence.toFixed(2)}</span>
                  <span>br={r.branches_evaluated}</span>
                  <span>nodes={r.nodes_expanded}</span>
                  <span style={{ color: "var(--cel-cyan)" }}>score={r.best_score.toFixed(3)}</span>
                  <span className="ml-auto" style={{ color: "var(--cel-text-3)" }}>{r.elapsed_ms.toFixed(2)} ms</span>
                </div>
              ))}
            </div>
          </>
        ) : (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {([["Frontier", paretoData?.frontier_size ?? 0], ["Hypervolume", (paretoData?.hypervolume_proxy ?? 0).toFixed(2)], ["Total Runs", paretoData?.total_runs ?? 0], ["Speedup", paretoData?.algorithmic_speedup !== undefined ? `${paretoData.algorithmic_speedup.toFixed(1)}x` : (paretoData?.source ?? "empty")]] as const).map(([label, val]) => (
                <div key={label} className="rounded-lg border px-2.5 py-1.5" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <div className="text-[10px] uppercase tracking-wider" style={{ color: "var(--cel-text-3)" }}>{label}</div>
                  <div className="text-sm font-semibold font-mono">{val}</div>
                </div>
              ))}
            </div>
            <form onSubmit={handleParetoProbeSubmit} className="flex flex-wrap items-center gap-2 text-xs">
              <select value={paretoGenerations} onChange={(e) => setParetoGenerations(Number(e.target.value))} aria-label="Pareto generations" className="rounded-md border px-2 py-1.5 text-xs outline-none" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}>
                {[0, 2, 3, 5].map((g) => <option key={g} value={g}>{g} gens</option>)}
              </select>
              <input type="number" min="0" max="100000" value={paretoSeed} onChange={(e) => setParetoSeed(e.target.value)} aria-label="Pareto seed" className="rounded-md border px-2 py-1.5 text-xs outline-none w-24 font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }} />
              <button type="submit" disabled={paretoLoading} className="px-3 py-1.5 rounded-md text-xs font-semibold border transition hover:bg-[var(--cel-hover)]" style={{ borderColor: "var(--cel-cyan)", color: "var(--cel-cyan)" }}>
                {paretoLoading ? "Evolving..." : "Run Pareto Probe"}
              </button>
            </form>
            {paretoError && (
              <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200 flex items-center gap-2">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />{paretoError}
              </div>
            )}
            {paretoData && Object.keys(paretoData.best_by_objective ?? {}).length > 0 && (
              <div className="flex flex-wrap items-center gap-2 text-[10.5px] font-mono">
                {Object.entries(paretoData.best_by_objective).map(([obj, winner]) => (
                  <span key={obj} className="px-2 py-0.5 rounded border border-emerald-400/35 bg-emerald-500/10 text-emerald-300">
                    best {obj}: {winner.id} ({Number(winner.value).toFixed(2)})
                  </span>
                ))}
              </div>
            )}
            <div className="space-y-1.5">
              {paretoFrontier.length === 0 && !paretoLoading && (
                <div className="rounded-lg border border-dashed p-4 text-center text-xs" style={{ borderColor: "var(--cel-hairline)", color: "var(--cel-text-3)" }}>
                  No Pareto frontier recorded yet. Run a Pareto probe above to evaluate non-dominated winners.
                </div>
              )}
              {paretoFrontier.map((c, idx) => (
                <div key={`${c.id}-${idx}`} className="rounded-lg border px-2.5 py-1.5 flex flex-wrap items-center gap-2 text-[11px] font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                  <span className="font-semibold" style={{ color: "var(--cel-cyan)" }}>{c.id}</span>
                  <span>corr={Number(c.correctness).toFixed(2)}</span>
                  <span>lat={Number(c.latency_ms).toFixed(3)}ms</span>
                  <span>mem={Number(c.memory_kb).toFixed(2)}KB</span>
                  <span>tok={Number(c.token_cost).toFixed(1)}</span>
                  {paretoData?.crowding_distances?.[idx] != null && (
                    <span className="ml-auto" style={{ color: "var(--cel-text-3)" }}>crowd={Number(paretoData.crowding_distances[idx]).toFixed(2)}</span>
                  )}
                </div>
              ))}
            </div>
            {paretoRuns.length > 0 && (
              <div className="pt-2 border-t space-y-1" style={{ borderColor: "var(--cel-hairline)" }}>
                <div className="text-[10px] uppercase tracking-wider font-mono" style={{ color: "var(--cel-text-3)" }}>Recent Runs</div>
                {paretoRuns.map((r) => (
                  <div key={r.run_id} className="rounded border px-2 py-1 flex flex-wrap items-center gap-2 text-[10.5px] font-mono" style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)" }}>
                    <span>{r.run_id}</span>
                    <span>gens={r.generations}</span>
                    <span>frontier={r.frontier_size}</span>
                    <span className="ml-auto" style={{ color: "var(--cel-cyan)" }}>hv={r.hypervolume_proxy.toFixed(2)}</span>
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
