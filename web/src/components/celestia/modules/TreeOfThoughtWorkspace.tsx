import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent, type WheelEvent as ReactWheelEvent } from "react";
import {
  CheckCircle2,
  Columns2,
  ExternalLink,
  FileCode2,
  GitFork,
  Maximize2,
  Minus,
  Play,
  Plus,
  RotateCcw,
  Square,
  XCircle,
} from "lucide-react";
import { isCelestiaPhaseTerminal, useCelestiaElapsed } from "../../../hooks/useCelestiaElapsed";
import { useWorkbenchStore } from "../../../store";
import type { CelestiaTreeNode, CelestiaTreeRun } from "../../../types";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { useCelestiaLayoutStore } from "../celestiaLayoutStore";
import {
  OrbitalBeacon,
  PhaseTelemetryRibbon,
  StatusChip,
} from "../CelestiaPrimitives";
import type { CelestiaModuleSlotProps } from "../types";

type TotViewMode = "graph" | "synthesis" | "split";

const NODE_W = 188;
const NODE_H = 56;
const H_GAP = 26;
const V_GAP = 68;
const PAD_X = 48;
const PAD_Y = 40;

function truncateEllipsis(text: string, maxChars: number): string {
  const clean = text.trim();
  if (clean.length <= maxChars) return clean;
  return `${clean.slice(0, maxChars - 1).trimEnd()}…`;
}

interface PlacedNode {
  node: CelestiaTreeNode;
  x: number; // center x
  y: number; // center y
}

interface TreeLayoutResult {
  placed: PlacedNode[];
  edges: Array<{ from: PlacedNode; to: PlacedNode; isWinner: boolean; isPruned: boolean }>;
  width: number;
  height: number;
}

/**
 * Collision-free subtree-width hierarchical tree layout.
 * Guarantees ZERO horizontal overlap even at 5 branches x depth 3 (up to 155 nodes).
 */
function computeTreeLayout(tree: CelestiaTreeRun | null, partialNodes: CelestiaTreeNode[]): TreeLayoutResult {
  const baseNodes = Array.isArray(tree?.nodes) ? tree!.nodes! : [];
  const mergedMap = new Map<string, CelestiaTreeNode>();
  for (const n of baseNodes) {
    if (n?.id) mergedMap.set(n.id, n);
  }
  for (const n of partialNodes) {
    if (n?.id) mergedMap.set(n.id, { ...(mergedMap.get(n.id) || {}), ...n });
  }
  const nodes = Array.from(mergedMap.values());
  if (nodes.length === 0) {
    return { placed: [], edges: [], width: 720, height: 320 };
  }

  const byId = new Map<string, CelestiaTreeNode>();
  nodes.forEach((n) => byId.set(n.id, n));

  const childrenMap = new Map<string, CelestiaTreeNode[]>();
  const roots: CelestiaTreeNode[] = [];

  for (const n of nodes) {
    const pid = n.parent_id;
    if (pid && pid !== n.id && byId.has(pid)) {
      const list = childrenMap.get(pid) || [];
      list.push(n);
      childrenMap.set(pid, list);
    } else {
      roots.push(n);
    }
  }

  // Deterministic ordering by depth then score desc
  const sortNodes = (arr: CelestiaTreeNode[]) =>
    arr.sort((a, b) => (b.score ?? 0) - (a.score ?? 0));
  sortNodes(roots);
  childrenMap.forEach(sortNodes);

  // Cycle-safe subtree width calculation
  const widthMemo = new Map<string, number>();
  const visiting = new Set<string>();
  const measureWidth = (id: string): number => {
    if (widthMemo.has(id)) return widthMemo.get(id)!;
    if (visiting.has(id)) return NODE_W;
    visiting.add(id);
    const kids = childrenMap.get(id) || [];
    let w = NODE_W;
    if (kids.length > 0) {
      const sum = kids.reduce((acc, k) => acc + measureWidth(k.id), 0) + (kids.length - 1) * H_GAP;
      w = Math.max(NODE_W, sum);
    }
    visiting.delete(id);
    widthMemo.set(id, w);
    return w;
  };

  const placed: PlacedNode[] = [];
  const placedMap = new Map<string, PlacedNode>();
  const assigned = new Set<string>();
  let maxDepthIdx = 0;

  const placeSubtree = (node: CelestiaTreeNode, leftX: number, depthIdx: number) => {
    if (assigned.has(node.id)) return;
    assigned.add(node.id);
    maxDepthIdx = Math.max(maxDepthIdx, depthIdx);

    const subW = measureWidth(node.id);
    const cx = leftX + subW / 2;
    const cy = PAD_Y + NODE_H / 2 + depthIdx * (NODE_H + V_GAP);
    const p: PlacedNode = { node, x: cx, y: cy };
    placed.push(p);
    placedMap.set(node.id, p);

    const kids = (childrenMap.get(node.id) || []).filter((k) => !assigned.has(k.id));
    if (kids.length > 0) {
      const totalKidsW =
        kids.reduce((acc, k) => acc + measureWidth(k.id), 0) + (kids.length - 1) * H_GAP;
      let cursor = cx - totalKidsW / 2;
      for (const k of kids) {
        const kw = measureWidth(k.id);
        placeSubtree(k, cursor, depthIdx + 1);
        cursor += kw + H_GAP;
      }
    }
  };

  let rootCursor = PAD_X;
  for (const r of roots) {
    const rw = measureWidth(r.id);
    placeSubtree(r, rootCursor, Math.max(0, typeof r.depth === "number" ? r.depth : 0));
    rootCursor += rw + H_GAP * 1.4;
  }

  // Fallback for any disconnected/cyclic nodes
  for (const n of nodes) {
    if (!assigned.has(n.id)) {
      const d = typeof n.depth === "number" ? Math.max(0, n.depth) : maxDepthIdx + 1;
      maxDepthIdx = Math.max(maxDepthIdx, d);
      const p: PlacedNode = {
        node: n,
        x: rootCursor + NODE_W / 2,
        y: PAD_Y + NODE_H / 2 + d * (NODE_H + V_GAP),
      };
      placed.push(p);
      placedMap.set(n.id, p);
      assigned.add(n.id);
      rootCursor += NODE_W + H_GAP;
    }
  }

  let maxX = 0;
  let maxY = 0;
  for (const p of placed) {
    maxX = Math.max(maxX, p.x + NODE_W / 2 + PAD_X);
    maxY = Math.max(maxY, p.y + NODE_H / 2 + PAD_Y);
  }

  const edges: TreeLayoutResult["edges"] = [];
  const edgeKeys = new Set<string>();
  const pushEdge = (fromId: string, toId: string) => {
    const key = `${fromId}->${toId}`;
    if (edgeKeys.has(key)) return;
    const from = placedMap.get(fromId);
    const to = placedMap.get(toId);
    if (!from || !to || from.node.id === to.node.id) return;
    edgeKeys.add(key);
    edges.push({
      from,
      to,
      isWinner: to.node.id === tree?.winner_id,
      isPruned: Boolean(to.node.pruned),
    });
  };

  for (const n of nodes) {
    if (n.parent_id) pushEdge(n.parent_id, n.id);
  }
  for (const e of tree?.edges || []) {
    const f = e.from || e.source;
    const t = e.to || e.target;
    if (f && t) pushEdge(f, t);
  }

  return {
    placed,
    edges,
    width: Math.max(640, Math.round(maxX)),
    height: Math.max(300, Math.round(maxY)),
  };
}

function coercePartialNode(raw: Record<string, unknown>, idx: number): CelestiaTreeNode {
  const id = String(raw.id || raw.node_id || `live_${idx}`);
  return {
    id,
    title: String(raw.title || id),
    strategy: raw.strategy ? String(raw.strategy) : undefined,
    proposal: raw.proposal ? String(raw.proposal) : undefined,
    code_snippet: raw.code_snippet ? String(raw.code_snippet) : undefined,
    score: Number(raw.score ?? 0),
    scores:
      raw.scores && typeof raw.scores === "object"
        ? (raw.scores as Record<string, number>)
        : undefined,
    pruned: Boolean(raw.pruned),
    verification_ok:
      typeof raw.verification_ok === "boolean" ? raw.verification_ok : null,
    verification_output: raw.verification_output
      ? String(raw.verification_output)
      : undefined,
    depth: typeof raw.depth === "number" ? raw.depth : 1,
    parent_id: raw.parent_id ? String(raw.parent_id) : "root",
  };
}

export function TreeOfThoughtWorkspace({ density, isCompactStage }: CelestiaModuleSlotProps) {
  const totRuns = useWorkbenchStore((s) => s.totRuns);
  const activeTree = useWorkbenchStore((s) => s.activeTree);
  const selectedTreeNodeId = useWorkbenchStore((s) => s.selectedTreeNodeId);
  const totLoading = useWorkbenchStore((s) => s.totLoading);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const celestiaPollingActive = useWorkbenchStore((s) => s.celestiaPollingActive);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const activeThreadId = useWorkbenchStore((s) => s.runtime.active_thread_id);

  const refreshTotHistory = useWorkbenchStore((s) => s.refreshTotHistory);
  const startTreeOfThought = useWorkbenchStore((s) => s.startTreeOfThought);
  const setActiveTree = useWorkbenchStore((s) => s.setActiveTree);
  const setSelectedTreeNodeId = useWorkbenchStore((s) => s.setSelectedTreeNodeId);
  const cancelCelestiaRun = useWorkbenchStore((s) => s.cancelCelestiaRun);
  const retryCelestiaRun = useWorkbenchStore((s) => s.retryCelestiaRun);
  const resyncCelestiaJobs = useWorkbenchStore((s) => s.resyncCelestiaJobs);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const setNav = useWorkbenchStore((s) => s.setNav);

  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);
  const openArtifactPreview = useCelestiaLayoutStore((s) => s.openArtifactPreview);
  const setDetailFocus = useCelestiaLayoutStore((s) => s.setDetailFocus);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);

  // Form controls
  const [problem, setProblem] = useState("");
  const [branches, setBranches] = useState(3);
  const [depth, setDepth] = useState(2);
  const [verifyCode, setVerifyCode] = useState(true);
  const [viewMode, setViewMode] = useState<TotViewMode>("graph");

  // Pan/Zoom SVG viewport state
  const viewportRef = useRef<HTMLDivElement>(null);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const dragRef = useRef<{ active: boolean; startX: number; startY: number; baseX: number; baseY: number }>({
    active: false,
    startX: 0,
    startY: 0,
    baseX: 0,
    baseY: 0,
  });

  // Load history on mount
  useEffect(() => {
    void refreshTotHistory(false);
  }, [refreshTotHistory]);

  // Auto-select totRuns[0] (winner or first node) on initial load (test_v9 requirement)
  useEffect(() => {
    if (!activeTree && totRuns.length > 0) {
      const first = totRuns[0];
      setActiveTree(first);
      const pick = first.winner_id || first.nodes?.[0]?.id || null;
      if (pick) setSelectedTreeNodeId(pick);
    } else if (activeTree && !selectedTreeNodeId && (activeTree.nodes?.length ?? 0) > 0) {
      const pick = activeTree.winner_id || activeTree.nodes![0].id;
      setSelectedTreeNodeId(pick);
    }
  }, [activeTree, totRuns, selectedTreeNodeId, setActiveTree, setSelectedTreeNodeId]);

  // Find active or most recent ToT job run
  const activeRun = useMemo(() => {
    for (const rid of celestiaRunOrder) {
      const r = celestiaRuns[rid];
      if (r && r.kind === "tot" && !isCelestiaPhaseTerminal(r.phase)) return r;
    }
    for (const rid of celestiaRunOrder) {
      const r = celestiaRuns[rid];
      if (r && r.kind === "tot") return r;
    }
    return null;
  }, [celestiaRuns, celestiaRunOrder]);

  const isRunning = Boolean(activeRun && !isCelestiaPhaseTerminal(activeRun.phase));
  const elapsed = useCelestiaElapsed(activeRun);

  // Merge live partial nodes as celestia.tree.branch_done arrives
  const partialNodes = useMemo<CelestiaTreeNode[]>(() => {
    if (!isRunning || !activeRun?.partialData) return [];
    const raw = (activeRun.partialData as Record<string, unknown>).nodes;
    if (!Array.isArray(raw)) return [];
    return raw.map((item, idx) =>
      coercePartialNode((item || {}) as Record<string, unknown>, idx)
    );
  }, [isRunning, activeRun]);

  // While a brand-new run is streaming with partial nodes, preview it live!
  const displayedTree = useMemo<CelestiaTreeRun | null>(() => {
    if (isRunning && partialNodes.length > 0) {
      return {
        run_id: activeRun!.runId,
        problem: String(activeRun!.requestPayload?.problem || activeRun!.label),
        nodes: partialNodes,
        edges: [],
      };
    }
    return activeTree;
  }, [isRunning, partialNodes, activeRun, activeTree]);

  const layout = useMemo(
    () => computeTreeLayout(displayedTree, isRunning ? partialNodes : []),
    [displayedTree, isRunning, partialNodes]
  );

  const fitToViewport = useCallback(() => {
    const vp = viewportRef.current;
    if (!vp) {
      setZoom(1);
      setPan({ x: 0, y: 0 });
      return;
    }
    const cw = Math.max(240, vp.clientWidth - 24);
    const ch = Math.max(200, vp.clientHeight - 24);
    const scaleX = cw / layout.width;
    const scaleY = ch / layout.height;
    const nextZoom = Math.max(0.35, Math.min(1.15, Math.min(scaleX, scaleY)));
    const ox = (vp.clientWidth - layout.width * nextZoom) / 2;
    const oy = Math.max(12, (vp.clientHeight - layout.height * nextZoom) / 2);
    setZoom(nextZoom);
    setPan({ x: ox, y: oy });
  }, [layout.width, layout.height]);

  useEffect(() => {
    const id = window.requestAnimationFrame(fitToViewport);
    return () => window.cancelAnimationFrame(id);
  }, [displayedTree?.run_id, layout.placed.length, fitToViewport]);

  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    if ((e.target as HTMLElement).closest("[data-tree-node='true']")) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = {
      active: true,
      startX: e.clientX,
      startY: e.clientY,
      baseX: pan.x,
      baseY: pan.y,
    };
  };

  const handlePointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current.active) return;
    setPan({
      x: dragRef.current.baseX + (e.clientX - dragRef.current.startX),
      y: dragRef.current.baseY + (e.clientY - dragRef.current.startY),
    });
  };

  const handlePointerUp = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current.active) return;
    dragRef.current.active = false;
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // ignore
    }
  };

  const handleWheel = (e: ReactWheelEvent<HTMLDivElement>) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    setZoom((z) => Math.max(0.3, Math.min(2.2, z * factor)));
  };

  const handleExplore = async () => {
    const clean = problem.trim();
    if (!clean || isRunning) return;
    await startTreeOfThought({
      problem: clean,
      branches,
      depth,
      verify_code: verifyCode,
      workspace: activeWorkspace || undefined,
      threadId: activeThreadId || "default",
    });
  };

  const handleInspectReport = () => {
    if (!activeTree) return;
    const isHtml = Boolean(activeTree.html_report);
    openArtifactPreview({
      id: `tot_${activeTree.run_id}`,
      title: `Tree Report: ${activeTree.problem.slice(0, 36)}`,
      kind: isHtml ? "html" : "markdown",
      content: activeTree.html_report || activeTree.synthesis_md || "No synthesis report available.",
      sourceTab: "tot",
    });
  };

  const handleOpenInCanvas = () => {
    if (!activeTree) return;
    const isHtml = Boolean(activeTree.html_report);
    setNav("chat");
    openArtifact(
      {
        id: `tot_${activeTree.run_id}`,
        kind: isHtml ? "html" : "markdown",
        title: `Celestia Tree: ${activeTree.problem.slice(0, 36)}`,
        language: isHtml ? "html" : "markdown",
        file_path: "",
        content: activeTree.html_report || activeTree.synthesis_md || "No synthesis report available.",
      },
      "preview"
    );
  };

  const selectNode = (nodeId: string) => {
    setSelectedTreeNodeId(nodeId);
    setDetailFocus("module");
    setRightInspectorTab("detail", true);
  };

  const hasReport = Boolean(activeTree?.html_report || activeTree?.synthesis_md);
  const padCls = density === "compact" ? "p-2.5" : "p-3";

  const graphPanel = (
    <div
      className="flex-1 min-h-0 flex flex-col cel-reticle-frame overflow-hidden"
      data-active={isRunning ? "true" : "false"}
    >
      <div className="cel-coord-bar shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <GitFork className="w-3 h-3 shrink-0" style={{ color: "var(--cel-iris)" }} />
          <span className="truncate">
            TREE GRAPH · {layout.placed.length} NODES
            {isRunning ? " · LIVE" : ""}
          </span>
        </div>
        <div className="flex items-center gap-1 shrink-0">
          <button
            type="button"
            onClick={() => setZoom((z) => Math.max(0.3, z * 0.85))}
            aria-label="Zoom out tree"
            className="px-1 py-0.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
          >
            <Minus className="w-3 h-3" />
          </button>
          <span className="w-9 text-center">{Math.round(zoom * 100)}%</span>
          <button
            type="button"
            onClick={() => setZoom((z) => Math.min(2.2, z * 1.18))}
            aria-label="Zoom in tree"
            className="px-1 py-0.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
          >
            <Plus className="w-3 h-3" />
          </button>
          <button
            type="button"
            onClick={fitToViewport}
            title="Fit tree to viewport"
            aria-label="Fit tree"
            className="px-1 py-0.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
          >
            <Maximize2 className="w-3 h-3" />
          </button>
          <button
            type="button"
            onClick={() => {
              setZoom(1);
              setPan({ x: 16, y: 12 });
            }}
            title="Reset zoom and pan"
            aria-label="Reset tree view"
            className="px-1 py-0.5 rounded-[var(--cel-r-chip)] hover:bg-[var(--cel-hover)]"
          >
            <RotateCcw className="w-3 h-3" />
          </button>
        </div>
      </div>

      <div
        ref={viewportRef}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        onWheel={handleWheel}
        className="flex-1 min-h-[260px] cel-dot-grid relative overflow-hidden cursor-grab active:cursor-grabbing select-none"
      >
        {layout.placed.length === 0 ? (
          <div
            className="h-full flex flex-col items-center justify-center gap-2 text-center p-6"
            style={{ color: "var(--cel-text-3)" }}
          >
            {isRunning ? (
              <>
                <OrbitalBeacon phase="tree_phase" size={20} />
                <span className="text-[12px]">Expanding reasoning branches...</span>
              </>
            ) : totLoading ? (
              <span className="text-[12px]">Loading reasoning trees...</span>
            ) : (
              <>
                <GitFork className="w-7 h-7 opacity-40" />
                <span className="text-[12px]">
                  Enter a problem above and click <strong>Explore Tree</strong>.
                </span>
              </>
            )}
          </div>
        ) : (
          <svg
            aria-label="Celestia Branching Reasoning Tree"
            width="100%"
            height="100%"
            className="block"
            style={{ overflow: "visible" }}
          >
            <g transform={`translate(${pan.x.toFixed(1)}, ${pan.y.toFixed(1)}) scale(${zoom.toFixed(3)})`}>
              {/* Smooth cubic Bézier edges */}
              {layout.edges.map((e, i) => {
                const x1 = e.from.x;
                const y1 = e.from.y + NODE_H / 2;
                const x2 = e.to.x;
                const y2 = e.to.y - NODE_H / 2;
                const midY = (y1 + y2) / 2;
                const d = `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`;
                return (
                  <path
                    key={`edge-${e.from.node.id}-${e.to.node.id}-${i}`}
                    d={d}
                    fill="none"
                    stroke={
                      e.isWinner
                        ? "var(--cel-gold)"
                        : e.isPruned
                        ? "var(--cel-hairline-strong)"
                        : "var(--cel-iris-line)"
                    }
                    strokeWidth={e.isWinner ? 2.2 : 1.4}
                    strokeDasharray={e.isPruned ? "4 4" : undefined}
                  />
                );
              })}

              {/* Branch nodes */}
              {layout.placed.map(({ node, x, y }) => {
                const isWinner = node.id === displayedTree?.winner_id;
                const isPruned = Boolean(node.pruned);
                const isSelected = selectedTreeNodeId === node.id;
                const strokeColor = isSelected
                  ? "var(--cel-cyan)"
                  : isWinner
                  ? "var(--cel-gold)"
                  : isPruned
                  ? "var(--cel-hairline-strong)"
                  : "var(--cel-iris)";
                const fillColor = isWinner
                  ? "var(--cel-gold-soft)"
                  : isSelected
                  ? "var(--cel-cyan-soft)"
                  : "var(--cel-surface)";
                const badgeColor = isWinner
                  ? "var(--cel-gold)"
                  : isPruned
                  ? "var(--cel-text-3)"
                  : "var(--cel-iris)";
                const statusLabel = isWinner
                  ? "WINNER"
                  : isPruned
                  ? "PRUNED"
                  : node.verification_ok === true
                  ? "VERIFIED"
                  : node.verification_ok === false
                  ? "FAIL"
                  : "EXPLORED";

                return (
                  <g
                    key={node.id}
                    data-tree-node="true"
                    className="cursor-pointer"
                    onClick={() => selectNode(node.id)}
                  >
                    <rect
                      x={x - NODE_W / 2}
                      y={y - NODE_H / 2}
                      width={NODE_W}
                      height={NODE_H}
                      rx={8}
                      fill={fillColor}
                      stroke={strokeColor}
                      strokeWidth={isSelected || isWinner ? 2 : 1.2}
                    />
                    <text
                      x={x}
                      y={y - 6}
                      textAnchor="middle"
                      fill="var(--cel-text-1)"
                      fontSize="11"
                      fontWeight="600"
                    >
                      <title>{node.title || node.id}</title>
                      {truncateEllipsis(node.title || node.id, 24)}
                    </text>
                    <text
                      x={x}
                      y={y + 13}
                      textAnchor="middle"
                      fill={badgeColor}
                      fontSize="10"
                      fontFamily="monospace"
                    >
                      {statusLabel} · {Math.round(node.score ?? 0)}
                    </text>
                    {node.verification_ok === true && (
                      <circle cx={x + NODE_W / 2 - 10} cy={y - NODE_H / 2 + 10} r={3.5} fill="var(--cel-state-ok)" />
                    )}
                    {node.verification_ok === false && (
                      <circle cx={x + NODE_W / 2 - 10} cy={y - NODE_H / 2 + 10} r={3.5} fill="var(--cel-state-err)" />
                    )}
                  </g>
                );
              })}
            </g>
          </svg>
        )}

        {/* Active Tree Legend */}
        {layout.placed.length > 0 && (
          <div
            className="absolute bottom-2.5 left-2.5 flex items-center gap-2 px-2 py-1 rounded-[var(--cel-r-chip)] border font-mono text-[10px] pointer-events-none"
            style={{
              backgroundColor: "var(--cel-overlay)",
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-3)",
            }}
          >
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-full" style={{ backgroundColor: "var(--cel-gold)" }} />
              Winner
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-full" style={{ backgroundColor: "var(--cel-iris)" }} />
              Explored
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="w-2 h-2 rounded-full" style={{ backgroundColor: "var(--cel-text-4)" }} />
              Pruned
            </span>
            <span>· Drag to pan · Ctrl+Scroll zoom</span>
          </div>
        )}
      </div>
    </div>
  );

  const synthesisPanel = (
    <div className="cel-panel flex-1 min-h-0 flex flex-col overflow-hidden">
      <div className="cel-coord-bar shrink-0">
        <span>SYNTHESIS REPORT</span>
        <div className="flex items-center gap-1.5">
          {activeTree?.confidence !== undefined && (
            <StatusChip label={`${activeTree.confidence}% CONF`} tone="ok" size="sm" />
          )}
          {activeTree?.duration_ms ? (
            <span>{(activeTree.duration_ms / 1000).toFixed(1)}s</span>
          ) : null}
        </div>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto p-4">
        {activeTree?.synthesis_md ? (
          <div className="max-w-[78ch]">
            <MarkdownRenderer content={activeTree.synthesis_md} />
          </div>
        ) : (
          <div className="py-10 text-center text-[12px]" style={{ color: "var(--cel-text-3)" }}>
            Run a reasoning tree to generate a synthesized solution report.
          </div>
        )}
      </div>
    </div>
  );

  return (
    <div className={`flex flex-col h-full min-h-0 gap-2.5 ${padCls}`}>
      {/* Launcher Bar */}
      <div className="cel-panel p-2.5 shrink-0 space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            value={problem}
            onChange={(e) => setProblem(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && problem.trim() && !isRunning) {
                void handleExplore();
              }
            }}
            placeholder="Describe a complex problem to explore via Tree of Thought..."
            aria-label="Tree of Thought problem input"
            className="cel-input flex-1 min-w-[200px] px-3 py-1.5"
          />

          <label
            className="inline-flex items-center gap-1.5 text-[11px] font-mono shrink-0"
            style={{ color: "var(--cel-text-2)" }}
          >
            <span>Branches</span>
            <select
              aria-label="Branches"
              value={branches}
              onChange={(e) => setBranches(Number(e.target.value))}
              className="cel-input px-2 py-1 text-[11px]"
            >
              {[2, 3, 4, 5].map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </label>

          <label
            className="inline-flex items-center gap-1.5 text-[11px] font-mono shrink-0"
            style={{ color: "var(--cel-text-2)" }}
          >
            <span>Depth</span>
            <select
              aria-label="Depth"
              value={depth}
              onChange={(e) => setDepth(Number(e.target.value))}
              className="cel-input px-2 py-1 text-[11px]"
            >
              {[1, 2, 3].map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          </label>

          <label
            className="inline-flex items-center gap-1.5 text-[11.5px] cursor-pointer shrink-0"
            style={{ color: "var(--cel-text-2)" }}
          >
            <input
              type="checkbox"
              checked={verifyCode}
              onChange={(e) => setVerifyCode(e.target.checked)}
            />
            Verify Code
          </label>

          {isRunning && activeRun ? (
            <button
              type="button"
              onClick={() => void cancelCelestiaRun(activeRun.runId)}
              className="cel-btn cel-btn-danger px-3 py-1.5 font-semibold shrink-0"
            >
              <Square className="w-3 h-3 fill-current" />
              Cancel
            </button>
          ) : (
            <button
              type="button"
              disabled={!problem.trim()}
              onClick={() => void handleExplore()}
              className="cel-btn cel-btn-cyan px-3.5 py-1.5 font-semibold shrink-0"
            >
              <Play className="w-3.5 h-3.5" />
              Explore Tree
            </button>
          )}
        </div>

        {/* Sub-bar: View mode, Pin Split, Report actions */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <div
              role="tablist"
              aria-label="Tree view mode"
              className="inline-flex items-center gap-0.5 p-0.5 rounded-[var(--cel-r-control)] border"
              style={{
                backgroundColor: "var(--cel-void)",
                borderColor: "var(--cel-hairline)",
              }}
            >
              {(["graph", "synthesis", "split"] as const).map((m) => {
                const active = viewMode === m;
                return (
                  <button
                    key={m}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setViewMode(m)}
                    className="px-2 py-0.5 rounded-[var(--cel-r-chip)] text-[11px] font-medium capitalize transition"
                    style={{
                      backgroundColor: active ? "var(--cel-iris-soft)" : "transparent",
                      color: active ? "var(--cel-iris)" : "var(--cel-text-3)",
                    }}
                  >
                    {m}
                  </button>
                );
              })}
            </div>

            {activeTree && !isRunning && (
              <span
                className="text-[11px] truncate max-w-[300px]"
                style={{ color: "var(--cel-text-2)" }}
                title={activeTree.problem}
              >
                {activeTree.problem}
              </span>
            )}
          </div>

          <div className="flex items-center gap-1.5">
            {hasReport && (
              <>
                <button
                  type="button"
                  onClick={handleInspectReport}
                  className="cel-btn px-2 py-1 text-[11px]"
                >
                  <FileCode2 className="w-3.5 h-3.5" />
                  Inspect Report
                </button>
                <button
                  type="button"
                  onClick={handleOpenInCanvas}
                  className="cel-btn cel-btn-cyan px-2 py-1 text-[11px]"
                >
                  <ExternalLink className="w-3.5 h-3.5" />
                  Open Report in Canvas
                </button>
              </>
            )}
            <button
              type="button"
              onClick={() => pinSplit({ kind: "tot" })}
              title="Pin Tree of Thought to Split-Stage"
              aria-label="Pin Split"
              className="cel-btn px-2 py-1 text-[11px]"
            >
              <Columns2 className="w-3.5 h-3.5" />
              {!isCompactStage && <span>Pin Split</span>}
            </button>
          </div>
        </div>
      </div>

      {/* Live Telemetry Ribbon */}
      {activeRun && (isRunning || activeRun.phase === "errored" || activeRun.phase === "cancelled") && (
        <div className="shrink-0">
          <PhaseTelemetryRibbon
            run={activeRun}
            elapsedMs={elapsed.elapsedMs}
            waitTier={elapsed.waitTier}
            pollingActive={celestiaPollingActive}
            onCancel={(rid) => void cancelCelestiaRun(rid)}
            onRetry={(rid) => void retryCelestiaRun(rid)}
            onCheckStatus={() => void resyncCelestiaJobs()}
            compact={isCompactStage}
          />
        </div>
      )}

      {/* Main Viewport */}
      <div className="flex-1 min-h-0 flex flex-col gap-2.5 overflow-hidden">
        {viewMode === "graph" && graphPanel}
        {viewMode === "synthesis" && synthesisPanel}
        {viewMode === "split" && (
          <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-2 gap-2.5 overflow-hidden">
            {graphPanel}
            {synthesisPanel}
          </div>
        )}
      </div>

      {/* Bottom Compact Run Strip (when multiple runs exist) */}
      {totRuns.length > 0 && (
        <div className="flex items-center gap-1.5 overflow-x-auto pb-0.5 shrink-0">
          {totRuns.slice(0, 8).map((r) => {
            const active = activeTree?.run_id === r.run_id;
            const verified = (r.nodes || []).some((n) => n.verification_ok === true);
            const failed = (r.nodes || []).some((n) => n.verification_ok === false);
            return (
              <button
                key={r.run_id}
                type="button"
                onClick={() => {
                  setActiveTree(r);
                  setSelectedTreeNodeId(r.winner_id || r.nodes?.[0]?.id || null);
                  setDetailFocus("module");
                }}
                className={`cel-btn px-2.5 py-1 text-[11px] shrink-0 max-w-[230px] ${
                  active ? "cel-btn-cyan" : ""
                }`}
              >
                {verified ? (
                  <CheckCircle2 className="w-3 h-3 shrink-0" style={{ color: "var(--cel-state-ok)" }} />
                ) : failed ? (
                  <XCircle className="w-3 h-3 shrink-0" style={{ color: "var(--cel-state-err)" }} />
                ) : null}
                <span className="truncate">{r.problem}</span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
