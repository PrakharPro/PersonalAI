import { useCallback, useEffect, useMemo, useState } from "react";
import { BookOpen, Loader2, Network, RefreshCw, Search, Wrench } from "lucide-react";
import { api } from "../api";
import type { ExperienceFix, ExperiencePlaybook, GraphEdge, GraphNode, GraphSnapshot } from "../types";

const KIND_COLORS: Record<string, string> = {
  project: "#7c6cff",
  repo: "#38bdf8",
  tool: "#34d399",
  concept: "#f472b6",
  decision: "#fbbf24",
  person: "#fb923c",
  service: "#a78bfa",
  file: "#60a5fa",
};

function colorForKind(kind?: string): string {
  return KIND_COLORS[String(kind || "concept").toLowerCase()] || "#94a3b8";
}

export function KnowledgeGraphView() {
  const [graph, setGraph] = useState<GraphSnapshot>({ nodes: [], edges: [] });
  const [fixes, setFixes] = useState<ExperienceFix[]>([]);
  const [playbooks, setPlaybooks] = useState<ExperiencePlaybook[]>([]);
  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [searchQ, setSearchQ] = useState("");
  const [loading, setLoading] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [gRes, fRes, pRes] = await Promise.all([
        api.experienceGraph().catch(() => ({ nodes: [], edges: [], stats: {} })),
        api.experienceFixes().catch(() => ({ fixes: [] })),
        api.experiencePlaybooks().catch(() => ({ playbooks: [] })),
      ]);
      setGraph({ nodes: gRes.nodes || [], edges: gRes.edges || [], stats: gRes.stats });
      setFixes(fRes.fixes || []);
      setPlaybooks(pRes.playbooks || []);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const runSearch = async () => {
    const q = searchQ.trim();
    if (!q) {
      await loadAll();
      return;
    }
    setLoading(true);
    try {
      const res = await api.experienceSearch(q);
      setFixes(res.fixes || []);
      setPlaybooks(res.playbooks || []);
      if (res.graph) setGraph(res.graph);
    } finally {
      setLoading(false);
    }
  };

  // Deterministic radial layout grouped by node kind
  const layout = useMemo(() => {
    const nodes = graph.nodes.slice(0, 48);
    const W = 720;
    const H = 380;
    const cx = W / 2;
    const cy = H / 2;
    const pos = new Map<string, { x: number; y: number; node: GraphNode }>();

    nodes.forEach((n, idx) => {
      const ring = idx < 10 ? 0 : idx < 26 ? 1 : 2;
      const ringCount = ring === 0 ? Math.min(10, nodes.length) : ring === 1 ? Math.min(16, nodes.length - 10) : Math.max(1, nodes.length - 26);
      const localIdx = ring === 0 ? idx : ring === 1 ? idx - 10 : idx - 26;
      const angle = (localIdx / Math.max(1, ringCount)) * Math.PI * 2 - Math.PI / 2 + ring * 0.35;
      const rx = ring === 0 ? 110 : ring === 1 ? 215 : 300;
      const ry = ring === 0 ? 78 : ring === 1 ? 132 : 168;
      pos.set(String(n.id), {
        x: cx + Math.cos(angle) * rx,
        y: cy + Math.sin(angle) * ry,
        node: n,
      });
    });
    return { W, H, pos, nodes };
  }, [graph.nodes]);

  const selectedEdges: GraphEdge[] = useMemo(() => {
    if (!selectedNode) return [];
    const sid = String(selectedNode.id);
    return graph.edges.filter((e) => String(e.source_id) === sid || String(e.target_id) === sid);
  }, [graph.edges, selectedNode]);

  return (
    <div className="space-y-4">
      {/* Search & Stats Header */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 flex-1 min-w-[240px]">
          <div className="flex-1 flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
            <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
            <input
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void runSearch();
              }}
              placeholder="Search learned fixes, playbooks, or entity graph..."
              className="flex-1 bg-transparent text-xs outline-none"
            />
          </div>
          <button
            type="button"
            onClick={() => void runSearch()}
            className="px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold"
          >
            Query
          </button>
          <button
            type="button"
            onClick={() => void loadAll()}
            className="p-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)]"
            title="Refresh graph"
          >
            {loading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[10.5px] font-mono text-[var(--text-muted)]">
          <span>Nodes: {graph.stats?.total_nodes ?? graph.nodes.length}</span>
          <span>• Edges: {graph.stats?.total_edges ?? graph.edges.length}</span>
          <span>• Fixes: {graph.stats?.total_fixes ?? fixes.length}</span>
          <span>• Playbooks: {graph.stats?.total_playbooks ?? playbooks.length}</span>
        </div>
      </div>

      {/* Interactive SVG Entity Graph + Node Inspector */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 rounded-2xl glass-card overflow-hidden flex flex-col">
          <div className="px-3.5 py-2 border-b border-[var(--border-subtle)] flex items-center justify-between text-[11px]">
            <span className="font-semibold inline-flex items-center gap-1.5">
              <Network className="w-3.5 h-3.5 text-[var(--accent)]" />
              Entity Knowledge Graph
            </span>
            <div className="flex flex-wrap items-center gap-2">
              {Object.entries(KIND_COLORS).slice(0, 6).map(([k, c]) => (
                <span key={k} className="inline-flex items-center gap-1 text-[10px] capitalize text-[var(--text-muted)]">
                  <span className="w-2 h-2 rounded-full" style={{ backgroundColor: c }} />
                  {k}
                </span>
              ))}
            </div>
          </div>

          <div className="bg-[var(--code-bg)] p-2 flex items-center justify-center min-h-[340px]">
            {layout.nodes.length === 0 ? (
              <div className="text-xs text-[var(--text-muted)] text-center max-w-xs space-y-1">
                <div>Knowledge Graph is ready.</div>
                <div className="text-[11px] opacity-75">
                  Entities and relationships are distilled automatically from chats, tools, and decisions.
                </div>
              </div>
            ) : (
              <svg
                viewBox={`0 0 ${layout.W} ${layout.H}`}
                aria-label="Interactive Entity Knowledge Graph"
                className="w-full h-[360px]"
              >
                {graph.edges.map((e, i) => {
                  const s = layout.pos.get(String(e.source_id));
                  const t = layout.pos.get(String(e.target_id));
                  if (!s || !t) return null;
                  const hi =
                    selectedNode &&
                    (String(selectedNode.id) === String(e.source_id) ||
                      String(selectedNode.id) === String(e.target_id));
                  return (
                    <g key={String(e.id ?? i)}>
                      <line
                        x1={s.x}
                        y1={s.y}
                        x2={t.x}
                        y2={t.y}
                        stroke={hi ? "#7c6cff" : "rgba(148,163,184,0.28)"}
                        strokeWidth={hi ? 2 : 1}
                      />
                    </g>
                  );
                })}
                {layout.nodes.map((n) => {
                  const pt = layout.pos.get(String(n.id));
                  if (!pt) return null;
                  const col = colorForKind(n.kind);
                  const active = selectedNode && String(selectedNode.id) === String(n.id);
                  const r = Math.min(18, Math.max(9, 8 + Number(n.weight || 1) * 1.4));
                  return (
                    <g
                      key={String(n.id)}
                      className="cursor-pointer"
                      onClick={() => setSelectedNode(n)}
                    >
                      {active && (
                        <circle cx={pt.x} cy={pt.y} r={r + 5} fill="none" stroke={col} strokeWidth={2} opacity={0.8} />
                      )}
                      <circle cx={pt.x} cy={pt.y} r={r} fill={col} fillOpacity={0.85} stroke="#0b0d14" strokeWidth={1.5} />
                      <text
                        x={pt.x}
                        y={pt.y + r + 12}
                        textAnchor="middle"
                        fill="var(--text-primary)"
                        fontSize="10"
                        fontFamily="Inter, sans-serif"
                      >
                        {n.name.length > 18 ? `${n.name.slice(0, 16)}…` : n.name}
                      </text>
                    </g>
                  );
                })}
              </svg>
            )}
          </div>
        </div>

        {/* Node Inspector */}
        <div className="p-4 rounded-2xl glass-card space-y-3 text-xs">
          <div className="font-semibold text-[var(--text-primary)]">Node Inspector</div>
          {!selectedNode ? (
            <div className="text-[11px] text-[var(--text-muted)]">
              Click any node in the graph to inspect its type, description, and connected relationships.
            </div>
          ) : (
            <div className="space-y-2.5">
              <div className="flex items-center gap-2">
                <span
                  className="w-2.5 h-2.5 rounded-full shrink-0"
                  style={{ backgroundColor: colorForKind(selectedNode.kind) }}
                />
                <span className="font-semibold text-sm text-[var(--text-primary)]">{selectedNode.name}</span>
                <span className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[10px] font-mono capitalize">
                  {selectedNode.kind}
                </span>
              </div>
              {selectedNode.description && (
                <p className="text-[11.5px] text-[var(--text-secondary)]">{selectedNode.description}</p>
              )}
              <div className="space-y-1.5 pt-1 border-t border-[var(--border-subtle)]">
                <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Edges ({selectedEdges.length})
                </div>
                {selectedEdges.length === 0 ? (
                  <div className="text-[11px] text-[var(--text-muted)]">No edges attached.</div>
                ) : (
                  selectedEdges.map((ed, idx) => (
                    <div
                      key={String(ed.id ?? idx)}
                      className="p-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] space-y-0.5"
                    >
                      <div className="font-mono text-[var(--accent-2)]">
                        {ed.source_name || ed.source_id} —[{ed.relation}]→ {ed.target_name || ed.target_id}
                      </div>
                      {ed.evidence && <div className="text-[10.5px] text-[var(--text-muted)]">{ed.evidence}</div>}
                    </div>
                  ))
                )}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Learned Error Fixes & Procedural Playbooks */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
          <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
            <Wrench className="w-3.5 h-3.5 text-[var(--warn)]" />
            Learned Error Fixes ({fixes.length})
          </div>
          {fixes.length === 0 ? (
            <div className="text-[11px] text-[var(--text-muted)]">No error fixes distilled yet.</div>
          ) : (
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {fixes.map((f) => (
                <div key={f.id} className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-[11px] text-[var(--warn)] truncate">{f.error_signature}</span>
                    <span className="text-[10px] font-mono text-[var(--ok)] shrink-0">×{f.success_count || 1}</span>
                  </div>
                  <div className="text-[11.5px] text-[var(--text-primary)]">{f.winning_fix}</div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
          <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
            <BookOpen className="w-3.5 h-3.5 text-[var(--accent)]" />
            Procedural Playbooks ({playbooks.length})
          </div>
          {playbooks.length === 0 ? (
            <div className="text-[11px] text-[var(--text-muted)]">No procedural playbooks recorded yet.</div>
          ) : (
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {playbooks.map((pb) => {
                let steps: string[] = Array.isArray(pb.steps) ? pb.steps : [];
                if (steps.length === 0 && pb.steps_json) {
                  try {
                    const parsed = JSON.parse(pb.steps_json);
                    if (Array.isArray(parsed)) steps = parsed.map(String);
                  } catch {
                    // ignore
                  }
                }
                return (
                  <div key={pb.id} className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)]">{pb.title}</span>
                      <span className="text-[10px] font-mono text-[var(--accent)]">×{pb.success_count || 1}</span>
                    </div>
                    {pb.summary && <div className="text-[11px] text-[var(--text-secondary)]">{pb.summary}</div>}
                    {steps.length > 0 && (
                      <div className="text-[10.5px] font-mono text-[var(--text-muted)]">
                        {steps.slice(0, 4).join(" → ")}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
