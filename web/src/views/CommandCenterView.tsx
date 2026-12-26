import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  BarChart3,
  Camera,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Crown,
  Database,
  ExternalLink,
  Eye,
  FileCode2,
  FileText,
  Globe,
  Hammer,
  HeartPulse,
  History,
  Infinity as InfinityIcon,
  LayoutGrid,
  Loader2,
  Network,
  Orbit,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Scale,
  Search,
  Shield,
  Smartphone,
  Sparkles,
  Terminal,
  Users,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import { EntityMedallion } from "../components/EntityVisuals";
import { useWorkbenchStore } from "../store";
import type { CommandCenterOverview, ForesightPrediction, MissionFinding, OuroborosOverview, ShadesStatusResponse, StewardStatusResponse, UserTwinStatusResponse } from "../types";

type ActivityCategory = "all" | "self_rag" | "steward" | "memory" | "tool";

interface ActivityFeedItem {
  id: string;
  category: Exclude<ActivityCategory, "all">;
  topic: string;
  title: string;
  summary: string;
  status: string;
  ts: number;
  iso_ts: string;
  source: string;
  details: Record<string, unknown>;
}

interface RAGTraceChunk {
  citation_id?: string;
  source_type?: "file" | "memory" | string;
  label?: string;
  file_path?: string;
  start_line?: number;
  end_line?: number;
  symbol?: string;
  memory_id?: number | null;
  category?: string;
  scope?: string;
  score?: number | null;
  snippet?: string;
  content?: string;
}

type RAGCitationItem = RAGTraceChunk;

interface RAGTraceItem {
  trace_id: string;
  thread_id?: string;
  query: string;
  scope: string;
  source_kind?: string;
  status: "retrieving" | "fetched" | "ready" | "error" | string;
  stages: string[];
  hit_count: number;
  duration_ms?: number | null;
  chunks: RAGTraceChunk[];
  citations: RAGCitationItem[];
  ts: number;
  iso_ts: string;
}

interface CitationPreviewState {
  citation: RAGCitationItem;
  loading: boolean;
  error: string | null;
  fileContent: string | null;
  fileRelPath: string;
  memoryReplay: Record<string, unknown> | null;
}

interface ActivitySnapshotPayload {
  ok?: boolean;
  events?: ActivityFeedItem[];
  counts?: Record<string, number>;
  self_rag?: Record<string, unknown>;
  brain_stats?: Record<string, number>;
  rag_traces?: RAGTraceItem[];
}

// --- PURE MEMORY JUMP HELPERS START ---
export const MEMORY_JOURNAL_JUMP_EVENT = "kiri:memory-journal-jump";
export const MEMORY_JOURNAL_JUMP_STORAGE_KEY = "kiri_pending_memory_journal_jump";
export const MEMORY_JOURNAL_JUMP_STATE_KEY = "memoryJournalJump";

export type MemoryJournalJumpTab = "facts" | "activity" | "graph";

export interface MemoryJournalJumpPayload {
  entryId: number | null;
  activityId?: number | null;
  tab: MemoryJournalJumpTab;
  query?: string;
  category?: string;
  snippet?: string;
  source: string;
  ts: number;
}

export interface MemoryJumpChunkInput {
  id?: unknown;
  source_type?: string;
  label?: string;
  file_path?: string;
  memory_id?: unknown;
  category?: string;
  snippet?: string;
  content?: string;
}

export interface MemoryJumpActivityInput {
  id?: string;
  category?: string;
  topic?: string;
  title?: string;
  summary?: string;
  details?: Record<string, unknown>;
}

export function parsePositiveMemoryId(raw: unknown): number | null {
  if (typeof raw === "number") {
    return Number.isSafeInteger(raw) && raw > 0 ? raw : null;
  }
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) return null;
    const n = Number(trimmed);
    return Number.isSafeInteger(n) && n > 0 ? n : null;
  }
  return null;
}

export function extractMemoryIdFromText(text: unknown): number | null {
  const match = /\b(?:memory[_\s-]*id|id)\s*[:=]\s*(\d+)\b|#(\d+)\b/i.exec(String(text ?? ""));
  if (!match) return null;
  return parsePositiveMemoryId(match[1] ?? match[2]);
}

export function parseJsonObject(raw: unknown): Record<string, unknown> | null {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, unknown>;
  }
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed.startsWith("{")) return null;
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>;
      }
    } catch {
      return null;
    }
  }
  return null;
}

export function extractMemoryIdFromRecord(
  obj: Record<string, unknown> | null | undefined,
  options?: { allowBareId?: boolean }
): number | null {
  if (!obj) return null;
  const direct = parsePositiveMemoryId(obj.memory_id) ?? parsePositiveMemoryId(obj.entry_id);
  if (direct !== null) return direct;
  if (Array.isArray(obj.target_ids)) {
    for (const tid of obj.target_ids) {
      const parsed = parsePositiveMemoryId(tid);
      if (parsed !== null) return parsed;
    }
  }
  const nestedMem = parseJsonObject(obj.memory);
  if (nestedMem) {
    const mid = parsePositiveMemoryId(nestedMem.id) ?? parsePositiveMemoryId(nestedMem.memory_id);
    if (mid !== null) return mid;
  }
  if (Array.isArray(obj.memories) && obj.memories.length > 0) {
    const first = parseJsonObject(obj.memories[0]);
    if (first) {
      const mid = parsePositiveMemoryId(first.id) ?? parsePositiveMemoryId(first.memory_id);
      if (mid !== null) return mid;
    }
  }
  if (options?.allowBareId !== false) {
    return parsePositiveMemoryId(obj.id);
  }
  return null;
}

export function buildMemoryJournalJumpFromChunk(
  chunk: MemoryJumpChunkInput | null | undefined,
  now: number = Date.now()
): MemoryJournalJumpPayload | null {
  if (!chunk) return null;
  const isMemType = String(chunk.source_type || "").toLowerCase() === "memory";
  const filePath = String(chunk.file_path || "").trim();
  const entryId =
    parsePositiveMemoryId(chunk.memory_id) ??
    (isMemType ? parsePositiveMemoryId(chunk.id) : null) ??
    (isMemType ? extractMemoryIdFromText(chunk.label) : null);
  if (entryId === null && (!isMemType || Boolean(filePath))) return null;
  const snippet = String(chunk.snippet || chunk.content || chunk.label || "").trim().slice(0, 200);
  const category = String(chunk.category || "").trim() || undefined;
  return {
    entryId,
    tab: "facts",
    category,
    snippet: snippet || undefined,
    query: entryId === null && snippet ? snippet.slice(0, 120) : undefined,
    source: "command_center_rag_chunk",
    ts: Number.isFinite(now) ? now : Date.now(),
  };
}

export function buildMemoryJournalJumpFromCitation(
  citation: MemoryJumpChunkInput | null | undefined,
  replayMem?: Record<string, unknown> | null,
  now: number = Date.now()
): MemoryJournalJumpPayload | null {
  if (!citation && !replayMem) return null;
  const isMemType = String(citation?.source_type || "").toLowerCase() === "memory";
  const entryId =
    parsePositiveMemoryId(replayMem?.id) ??
    parsePositiveMemoryId(citation?.memory_id) ??
    (isMemType ? extractMemoryIdFromText(citation?.label) : null);
  if (!isMemType && entryId === null) return null;
  const category = String(replayMem?.category || citation?.category || "").trim() || undefined;
  const snippet =
    String(replayMem?.content || citation?.snippet || citation?.content || citation?.label || "")
      .trim()
      .slice(0, 200) || undefined;
  return {
    entryId,
    tab: "facts",
    category,
    snippet,
    query: entryId === null && snippet ? snippet.slice(0, 120) : undefined,
    source: "command_center_citation",
    ts: Number.isFinite(now) ? now : Date.now(),
  };
}

export function buildMemoryJournalJumpFromActivity(
  ev: MemoryJumpActivityInput | null | undefined,
  now: number = Date.now()
): MemoryJournalJumpPayload | null {
  if (!ev) return null;
  const details =
    ev.details && typeof ev.details === "object" && !Array.isArray(ev.details)
      ? (ev.details as Record<string, unknown>)
      : {};
  const topic = String(ev.topic || "").trim().toLowerCase();
  const category = String(ev.category || "").trim().toLowerCase();
  const ts = Number.isFinite(now) ? now : Date.now();

  if (topic === "memory.activity") {
    const entryId =
      extractMemoryIdFromRecord(details, { allowBareId: false }) ??
      extractMemoryIdFromText(ev.summary) ??
      extractMemoryIdFromText(ev.title);
    const activityId =
      parsePositiveMemoryId(details.id) ??
      (() => {
        const m = /^mem:act:(\d+)$/.exec(String(ev.id || ""));
        return m ? parsePositiveMemoryId(m[1]) : null;
      })();
    const snippet = String(details.summary || ev.summary || ev.title || "").trim().slice(0, 200) || undefined;
    if (entryId !== null) {
      return {
        entryId,
        activityId,
        tab: "facts",
        snippet,
        source: "command_center_activity",
        ts,
      };
    }
    return {
      entryId: null,
      activityId,
      tab: "activity",
      query: snippet ? snippet.slice(0, 120) : undefined,
      snippet,
      source: "command_center_activity",
      ts,
    };
  }

  if (topic.startsWith("experience.")) {
    const q = String(details.error_signature || details.title || ev.title || "").trim().slice(0, 120) || undefined;
    const snippet = String(details.winning_fix || ev.summary || ev.title || "").trim().slice(0, 200) || undefined;
    return {
      entryId: null,
      tab: "graph",
      query: q,
      snippet,
      source: "command_center_experience",
      ts,
    };
  }

  if (topic.startsWith("memory.")) {
    const entryId =
      extractMemoryIdFromRecord(details, { allowBareId: true }) ??
      (() => {
        const m = /^mem:(?:rec|memory\.[^:]+):(\d+)$/.exec(String(ev.id || ""));
        return m ? parsePositiveMemoryId(m[1]) : null;
      })() ??
      extractMemoryIdFromText(ev.summary) ??
      extractMemoryIdFromText(ev.title);
    const memCategory =
      typeof details.category === "string" && details.category.trim() ? details.category.trim() : undefined;
    const snippet = String(details.content || ev.summary || ev.title || "").trim().slice(0, 200) || undefined;
    return {
      entryId,
      tab: "facts",
      category: memCategory,
      snippet,
      query: entryId === null && snippet ? snippet.slice(0, 120) : undefined,
      source: "command_center_activity",
      ts,
    };
  }

  if (category === "memory") {
    const entryId =
      extractMemoryIdFromRecord(details, { allowBareId: false }) ??
      extractMemoryIdFromRecord(parseJsonObject(details.output_preview), { allowBareId: true }) ??
      extractMemoryIdFromRecord(parseJsonObject(details.args_preview), { allowBareId: true }) ??
      extractMemoryIdFromText(ev.summary) ??
      extractMemoryIdFromText(ev.title);
    const toolName = String(details.tool_name || "").trim().toLowerCase();
    const tab: MemoryJournalJumpTab = toolName === "experience_record" && entryId === null ? "graph" : "facts";
    const snippet = String(details.summary || ev.summary || ev.title || "").trim().slice(0, 200) || undefined;
    return {
      entryId,
      tab,
      snippet,
      query: entryId === null && snippet ? snippet.slice(0, 120) : undefined,
      source: "command_center_activity",
      ts,
    };
  }

  if (category === "self_rag") {
    const lists: unknown[] = [];
    if (Array.isArray(details.citations)) lists.push(...details.citations);
    if (Array.isArray(details.chunks)) lists.push(...details.chunks);
    for (const item of lists) {
      const obj = parseJsonObject(item);
      if (!obj) continue;
      const hit = buildMemoryJournalJumpFromChunk(obj as MemoryJumpChunkInput, ts);
      if (hit) {
        return { ...hit, source: "command_center_activity_rag" };
      }
    }
    return null;
  }

  const fallbackMemId = parsePositiveMemoryId(details.memory_id);
  if (fallbackMemId !== null) {
    return {
      entryId: fallbackMemId,
      tab: "facts",
      snippet: String(ev.summary || ev.title || "").trim().slice(0, 200) || undefined,
      source: "command_center_activity",
      ts,
    };
  }
  return null;
}

export function buildMemoryJournalJumpUrl(currentHref: string, payload: MemoryJournalJumpPayload): string {
  const url = new URL(currentHref || "/", "http://127.0.0.1");
  url.searchParams.set("route", "memory");
  url.searchParams.delete("entry_id");
  url.searchParams.delete("memory_id");
  url.searchParams.delete("activity_id");
  url.searchParams.delete("memory_tab");
  url.searchParams.delete("memory_query");
  if (payload.entryId !== null) {
    url.searchParams.set("memory_id", String(payload.entryId));
  } else if (payload.activityId !== undefined && payload.activityId !== null) {
    url.searchParams.set("activity_id", String(payload.activityId));
  }
  if (payload.tab && payload.tab !== "facts") {
    url.searchParams.set("memory_tab", payload.tab);
  }
  if (payload.entryId === null && payload.query) {
    url.searchParams.set("memory_query", payload.query);
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

export function buildMemoryJournalJumpHistoryState(
  currentState: unknown,
  payload: MemoryJournalJumpPayload
): Record<string, unknown> {
  const base =
    currentState && typeof currentState === "object" && !Array.isArray(currentState)
      ? { ...(currentState as Record<string, unknown>) }
      : {};
  base[MEMORY_JOURNAL_JUMP_STATE_KEY] = payload;
  return base;
}
// --- PURE MEMORY JUMP HELPERS END ---

const RAG_STAGE_ORDER = ["retrieval_start", "chunks_fetched", "citation_ready"] as const;

function formatSimilarityScore(score: unknown): { numeric: string; pct: number; badgeCls: string; barCls: string } | null {
  if (typeof score !== "number" || !Number.isFinite(score)) return null;
  const pct = Math.max(0, Math.min(100, Math.round(score * 100)));
  const numeric = score.toFixed(3);
  if (score >= 0.7) {
    return {
      numeric,
      pct,
      badgeCls: "bg-emerald-500/15 text-emerald-300 border-emerald-400/30",
      barCls: "bg-emerald-400",
    };
  }
  if (score >= 0.4) {
    return {
      numeric,
      pct,
      badgeCls: "bg-amber-500/15 text-amber-300 border-amber-400/30",
      barCls: "bg-amber-400",
    };
  }
  return {
    numeric,
    pct,
    badgeCls: "bg-slate-500/15 text-slate-300 border-slate-400/30",
    barCls: "bg-slate-400",
  };
}

function extToArtifactLang(path: string): string {
  const ext = (path.split(".").pop() || "").toLowerCase();
  if (ext === "py") return "python";
  if (ext === "ts" || ext === "tsx") return "typescript";
  if (ext === "js" || ext === "jsx") return "javascript";
  if (ext === "json") return "json";
  if (ext === "md") return "markdown";
  if (ext === "html" || ext === "htm") return "html";
  if (ext === "css" || ext === "scss") return "css";
  if (ext === "toml") return "toml";
  return "text";
}

function deriveCitationFromChunk(raw: RAGTraceChunk, idx: number): RAGCitationItem {
  const fp = String(raw.file_path || "").trim();
  const isMem = raw.source_type === "memory" || (!fp && raw.memory_id !== undefined && raw.memory_id !== null);
  const sl = Number(raw.start_line ?? (isMem ? 0 : 1));
  const el = Number(raw.end_line ?? sl);
  const base = fp ? fp.split(/[\\/]/).pop() || fp : "source";
  const label =
    raw.label ||
    (isMem
      ? raw.memory_id
        ? `Memory #${raw.memory_id} [${raw.category || "facts"}]`
        : `Memory [${raw.category || "memory"}]`
      : el !== sl
      ? `${base}:${sl}-${el}`
      : `${base}:${sl}`);
  return {
    ...raw,
    citation_id: raw.citation_id || `${isMem ? "M" : "S"}${idx}`,
    source_type: isMem ? "memory" : "file",
    label,
    file_path: fp,
    start_line: sl,
    end_line: el,
    snippet: String(raw.snippet || raw.content || "").slice(0, 320),
  };
}

function applyActivityEventToRagTraces(prev: RAGTraceItem[], ev: ActivityFeedItem): RAGTraceItem[] {
  if (ev.category !== "self_rag" || ev.topic === "indexer.progress") return prev;
  const details = (ev.details || {}) as Record<string, unknown>;
  const traceId = String(details.trace_id || ev.id || "").trim();
  if (!traceId) return prev;

  const existingIdx = prev.findIndex((t) => t.trace_id === traceId);
  const cur: RAGTraceItem =
    existingIdx >= 0
      ? { ...prev[existingIdx], stages: [...prev[existingIdx].stages] }
      : {
          trace_id: traceId,
          thread_id: String(details.thread_id || ""),
          query: String(details.query || ev.summary || ""),
          scope: String(details.scope || "all"),
          source_kind: String(details.source_kind || (details.scope === "memory" ? "memory" : "file")),
          status: "retrieving",
          stages: [],
          hit_count: 0,
          duration_ms: null,
          chunks: [],
          citations: [],
          ts: ev.ts,
          iso_ts: ev.iso_ts,
        };

  if (ev.ts >= cur.ts) {
    cur.ts = ev.ts;
    cur.iso_ts = ev.iso_ts;
  }
  if (typeof details.query === "string" && details.query.trim()) cur.query = details.query.trim();
  if (typeof details.scope === "string" && details.scope.trim()) cur.scope = details.scope.trim();
  if (typeof details.source_kind === "string" && details.source_kind.trim()) cur.source_kind = details.source_kind.trim();
  if (typeof details.thread_id === "string" && details.thread_id.trim()) cur.thread_id = details.thread_id.trim();
  if (typeof details.duration_ms === "number" && Number.isFinite(details.duration_ms)) {
    cur.duration_ms = Math.round(details.duration_ms);
  }

  let stage = String(details.stage || "").toLowerCase();
  if (!stage) {
    if (ev.topic.endsWith("retrieval_start")) stage = "retrieval_start";
    else if (ev.topic.endsWith("chunks_fetched")) stage = "chunks_fetched";
    else if (ev.topic.endsWith("citation_ready")) stage = "citation_ready";
  }
  if (stage && (RAG_STAGE_ORDER as readonly string[]).includes(stage) && !cur.stages.includes(stage)) {
    cur.stages = RAG_STAGE_ORDER.filter((s) => cur.stages.includes(s) || s === stage);
  }

  if (Array.isArray(details.chunks) && details.chunks.length > 0) {
    cur.chunks = (details.chunks as RAGTraceChunk[]).slice(0, 8);
  }
  if (typeof details.hit_count === "number" && Number.isFinite(details.hit_count)) {
    cur.hit_count = details.hit_count;
  } else if (cur.chunks.length > 0 && cur.hit_count === 0) {
    cur.hit_count = cur.chunks.length;
  }
  if (Array.isArray(details.citations) && details.citations.length > 0) {
    cur.citations = (details.citations as RAGCitationItem[]).slice(0, 12).map((c, i) => deriveCitationFromChunk(c, i + 1));
  } else if (cur.citations.length === 0 && cur.chunks.length > 0) {
    cur.citations = cur.chunks.slice(0, 12).map((c, i) => deriveCitationFromChunk(c, i + 1));
  }

  if (ev.status === "error" || Boolean(details.error)) {
    cur.status = "error";
  } else if (cur.stages.includes("citation_ready") || ((ev.topic === "self_rag.retrieval" || ev.topic === "chat.tool_trace") && ev.status === "ok")) {
    cur.status = "ready";
  } else if (cur.stages.includes("chunks_fetched")) {
    cur.status = "fetched";
  } else {
    cur.status = "retrieving";
  }

  const next = existingIdx >= 0 ? [...prev.slice(0, existingIdx), cur, ...prev.slice(existingIdx + 1)] : [cur, ...prev];
  return next.sort((a, b) => b.ts - a.ts).slice(0, 24);
}

interface RAGTracePanelProps {
  traces: RAGTraceItem[];
  streamState: "connecting" | "live" | "reconnecting" | "paused";
  collapsed: boolean;
  onToggleCollapse: () => void;
  expandedIds: Record<string, boolean>;
  onToggleTrace: (traceId: string) => void;
  activeCitation: CitationPreviewState | null;
  onOpenCitation: (citation: RAGCitationItem) => void;
  onCloseCitation: () => void;
  onOpenFileInCanvas: (citation: RAGCitationItem, content: string | null, relPath: string) => void;
  onOpenMemoryJournal: (payload: MemoryJournalJumpPayload | null) => void;
}

function RAGTracePanel({
  traces,
  streamState,
  collapsed,
  onToggleCollapse,
  expandedIds,
  onToggleTrace,
  activeCitation,
  onOpenCitation,
  onCloseCitation,
  onOpenFileInCanvas,
  onOpenMemoryJournal,
}: RAGTracePanelProps) {
  const isActivelyRetrieving = traces.some((t) => t.status === "retrieving");
  const chunkTotal = traces.reduce((acc, t) => acc + (t.chunks.length || t.hit_count || 0), 0);
  const citationTotal = traces.reduce((acc, t) => acc + t.citations.length, 0);

  const previewLines = (() => {
    if (!activeCitation?.fileContent || activeCitation.citation.source_type === "memory") return [];
    const allLines = activeCitation.fileContent.split(/\r?\n/);
    const start = Math.max(1, Number(activeCitation.citation.start_line || 1));
    const end = Math.max(start, Number(activeCitation.citation.end_line || start));
    const fromIdx = Math.max(0, start - 6);
    const toIdx = Math.min(allLines.length, end + 5);
    return allLines.slice(fromIdx, toIdx).map((text, offset) => {
      const lineNo = fromIdx + offset + 1;
      return { lineNo, text, cited: lineNo >= start && lineNo <= end };
    });
  })();

  const replayMem = activeCitation?.memoryReplay?.memory as Record<string, unknown> | undefined;
  const replaySteps = Array.isArray(activeCitation?.memoryReplay?.reasoning_trace)
    ? (activeCitation.memoryReplay.reasoning_trace as Array<Record<string, unknown>>)
    : [];

  return (
    <section
      aria-label="Live Self-RAG Trace Panel"
      className="p-4 rounded-2xl glass-card border-amber-400/30 space-y-3 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={onToggleCollapse}
          className="flex flex-wrap items-center gap-2 text-left hover:opacity-90 transition"
        >
          {collapsed ? (
            <ChevronRight className="w-4 h-4 text-amber-300" />
          ) : (
            <ChevronDown className="w-4 h-4 text-amber-300" />
          )}
          <span
            className={`w-2 h-2 rounded-full ${
              isActivelyRetrieving
                ? "bg-amber-400 animate-pulse"
                : streamState === "live"
                ? "bg-emerald-400 animate-pulse"
                : "bg-[var(--text-muted)]"
            }`}
          />
          <Search className="w-4 h-4 text-amber-300" />
          <span className="font-semibold text-[var(--text-primary)]">
            Live Self-RAG Trace &amp; Source Citations
          </span>
          <span
            className={`px-2 py-0.5 rounded-full text-[10px] font-mono border ${
              isActivelyRetrieving
                ? "bg-amber-500/20 text-amber-200 border-amber-400/40"
                : streamState === "live"
                ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"
                : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
            }`}
          >
            {isActivelyRetrieving ? "STREAMING" : streamState === "live" ? "LIVE SSE" : streamState.toUpperCase()}
          </span>
        </button>
        <div className="font-mono text-[10.5px] text-[var(--text-muted)]">
          {traces.length} trace{traces.length !== 1 ? "s" : ""} • {chunkTotal} chunks • {citationTotal} citations
        </div>
      </div>

      {!collapsed && (
        <div className="space-y-2.5">
          {traces.length === 0 ? (
            <div className="p-5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-center text-[11px] text-[var(--text-muted)]">
              Waiting for Self-RAG retrieval steps. Queries, fetched chunks with similarity scores, and clickable source citations stream here in real time.
            </div>
          ) : (
            <div className="space-y-2 max-h-96 overflow-y-auto pr-1">
              {traces.map((tr, idx) => {
                const isExpanded = expandedIds[tr.trace_id] ?? (idx === 0 || tr.status === "retrieving");
                const hasStart = tr.stages.includes("retrieval_start") || tr.stages.length > 0;
                const hasChunks = tr.stages.includes("chunks_fetched") || tr.chunks.length > 0 || tr.status === "ready";
                const hasCites = tr.stages.includes("citation_ready") || tr.citations.length > 0;
                const isMemScope = tr.scope === "memory" || tr.source_kind === "memory";

                return (
                  <div
                    key={tr.trace_id}
                    className="rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] p-3 space-y-2"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => onToggleTrace(tr.trace_id)}
                        className="flex items-center gap-1.5 text-left min-w-0 flex-1"
                      >
                        {isExpanded ? (
                          <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
                        ) : (
                          <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
                        )}
                        <span
                          className={`px-1.5 py-0 rounded border text-[9.5px] font-mono shrink-0 ${
                            isMemScope
                              ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"
                              : "bg-amber-500/15 text-amber-300 border-amber-400/30"
                          }`}
                        >
                          {tr.scope || "all"}
                        </span>
                        <span className="font-semibold text-[var(--text-primary)] truncate" title={tr.query}>
                          {tr.query || "Self-RAG retrieval"}
                        </span>
                      </button>
                      <span className="font-mono text-[10px] text-[var(--text-muted)] shrink-0">
                        {formatActivityTime(tr.ts)}
                      </span>
                    </div>

                    {/* 3-step lifecycle progress */}
                    <div className="flex flex-wrap items-center gap-1.5 text-[10px] font-mono">
                      <span
                        className={`px-2 py-0.5 rounded-full border inline-flex items-center gap-1 ${
                          hasStart
                            ? "bg-amber-500/10 text-amber-200 border-amber-400/30"
                            : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                        }`}
                      >
                        {tr.status === "retrieving" ? (
                          <Loader2 className="w-2.5 h-2.5 animate-spin" />
                        ) : (
                          <Check className="w-2.5 h-2.5" />
                        )}
                        1. Retrieval
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-full border inline-flex items-center gap-1 ${
                          hasChunks
                            ? "bg-cyan-500/10 text-cyan-200 border-cyan-400/30"
                            : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                        }`}
                      >
                        {hasChunks ? <Check className="w-2.5 h-2.5" /> : <Clock className="w-2.5 h-2.5" />}
                        2. Chunks ({tr.chunks.length || tr.hit_count}
                        {typeof tr.duration_ms === "number" && tr.duration_ms > 0 ? ` • ${tr.duration_ms}ms` : ""})
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-full border inline-flex items-center gap-1 ${
                          hasCites
                            ? "bg-emerald-500/10 text-emerald-200 border-emerald-400/30"
                            : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                        }`}
                      >
                        {hasCites ? <Check className="w-2.5 h-2.5" /> : <Clock className="w-2.5 h-2.5" />}
                        3. Citations ({tr.citations.length})
                      </span>
                    </div>

                    {/* Clickable citation chips (always visible) */}
                    {tr.citations.length > 0 && (
                      <div className="flex flex-wrap items-center gap-1.5">
                        {tr.citations.map((cit, cIdx) => {
                          const isMem = cit.source_type === "memory";
                          const scoreInfo = formatSimilarityScore(cit.score);
                          const isSelected =
                            activeCitation?.citation.citation_id === cit.citation_id &&
                            activeCitation?.citation.label === cit.label;
                          return (
                            <button
                              key={`${tr.trace_id}:cit:${cit.citation_id || cIdx}`}
                              type="button"
                              onClick={() => onOpenCitation(cit)}
                              className={`px-2 py-1 rounded-lg border text-[10px] font-mono inline-flex items-center gap-1.5 transition ${
                                isSelected
                                  ? "ring-1 ring-[var(--accent)] border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--text-primary)]"
                                  : isMem
                                  ? "bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-200 border-emerald-400/30"
                                  : "bg-amber-500/10 hover:bg-amber-500/20 text-amber-200 border-amber-400/30"
                              }`}
                            >
                              {isMem ? <Database className="w-2.5 h-2.5" /> : <FileCode2 className="w-2.5 h-2.5" />}
                              <span className="opacity-80">[{cit.citation_id || cIdx + 1}]</span>
                              <span className="truncate max-w-[180px]">{cit.label || cit.file_path || "Source"}</span>
                              {scoreInfo && <span className="opacity-85">{scoreInfo.numeric}</span>}
                              <ExternalLink className="w-2.5 h-2.5 opacity-70" />
                            </button>
                          );
                        })}
                      </div>
                    )}

                    {/* Expanded retrieved chunks with similarity score bars */}
                    {isExpanded && tr.chunks.length > 0 && (
                      <div className="space-y-1.5 pt-1.5 border-t border-[var(--border-subtle)]">
                        {tr.chunks.map((ch, chIdx) => {
                          const isMem = ch.source_type === "memory";
                          const scoreInfo = formatSimilarityScore(ch.score);
                          const label =
                            ch.label ||
                            (isMem
                              ? ch.memory_id
                                ? `Memory #${ch.memory_id} [${ch.category || "facts"}]`
                                : `Memory [${ch.category || "memory"}]`
                              : `${String(ch.file_path || "source").split(/[\\/]/).pop()}:${ch.start_line ?? 1}-${ch.end_line ?? ch.start_line ?? 1}`);
                          const snippet = String(ch.snippet || ch.content || "").slice(0, 260);
                          const memJump = buildMemoryJournalJumpFromChunk(ch);
                          return (
                            <div
                              key={`${tr.trace_id}:ch:${chIdx}`}
                              role="button"
                              tabIndex={0}
                              onClick={() => onOpenCitation(deriveCitationFromChunk(ch, chIdx + 1))}
                              onKeyDown={(e) => {
                                if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) {
                                  e.preventDefault();
                                  onOpenCitation(deriveCitationFromChunk(ch, chIdx + 1));
                                }
                              }}
                              className="w-full p-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-amber-400/50 text-left transition space-y-1.5 cursor-pointer"
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[10px]">
                                <span
                                  className={`inline-flex items-center gap-1.5 truncate ${
                                    isMem ? "text-emerald-200" : "text-amber-200"
                                  }`}
                                  title={ch.file_path || label}
                                >
                                  {isMem ? <Database className="w-3 h-3 shrink-0" /> : <FileText className="w-3 h-3 shrink-0" />}
                                  <span className="truncate">
                                    {label}
                                    {ch.symbol ? ` (${ch.symbol})` : ""}
                                  </span>
                                </span>
                                <div className="inline-flex items-center gap-2 shrink-0">
                                  {memJump && (
                                    <button
                                      type="button"
                                      onClick={(e) => {
                                        e.stopPropagation();
                                        onOpenMemoryJournal(memJump);
                                      }}
                                      className="px-2 py-0.5 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10px] font-sans font-medium inline-flex items-center gap-1 shrink-0 transition"
                                      title="Open in Memory Journal"
                                    >
                                      <ExternalLink className="w-2.5 h-2.5" />
                                      Open in Memory Journal
                                    </button>
                                  )}
                                  {scoreInfo && (
                                    <span className="inline-flex items-center gap-2 shrink-0">
                                      <span className="w-16 h-1.5 rounded-full bg-white/10 overflow-hidden">
                                        <span
                                          className={`block h-full rounded-full ${scoreInfo.barCls}`}
                                          style={{ width: `${scoreInfo.pct}%` }}
                                        />
                                      </span>
                                      <span className={`px-1.5 py-0 rounded border text-[9.5px] ${scoreInfo.badgeCls}`}>
                                        {scoreInfo.numeric} • {scoreInfo.pct}%
                                      </span>
                                    </span>
                                  )}
                                </div>
                              </div>
                              {snippet && (
                                <pre className="text-[10px] font-mono text-[var(--text-secondary)] whitespace-pre-wrap break-words max-h-16 overflow-hidden">
                                  {snippet}
                                </pre>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {/* Inline Source Context Drawer */}
          {activeCitation && (
            <div className="rounded-xl bg-[var(--bg-elevated)] border border-[var(--accent)]/40 p-3 space-y-2.5">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="space-y-0.5 min-w-0">
                  <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
                    <span className="px-1.5 py-0 rounded bg-[var(--accent-soft)] text-[var(--accent)]">
                      [{activeCitation.citation.citation_id || "S1"}]
                    </span>
                    <span className="font-semibold text-[var(--text-primary)] truncate">
                      {activeCitation.citation.label || activeCitation.citation.file_path || "Source Context"}
                    </span>
                    {formatSimilarityScore(activeCitation.citation.score) && (
                      <span className="text-emerald-300">
                        score {formatSimilarityScore(activeCitation.citation.score)?.numeric}
                      </span>
                    )}
                  </div>
                  {activeCitation.citation.file_path && (
                    <div className="font-mono text-[10px] text-[var(--text-muted)] truncate">
                      {activeCitation.fileRelPath || activeCitation.citation.file_path}
                    </div>
                  )}
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  {activeCitation.citation.source_type === "memory" ? (
                    <button
                      type="button"
                      onClick={() =>
                        onOpenMemoryJournal(
                          buildMemoryJournalJumpFromCitation(activeCitation.citation, replayMem)
                        )
                      }
                      className="px-2 py-1 rounded-lg bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10.5px] font-medium inline-flex items-center gap-1"
                    >
                      <ExternalLink className="w-3 h-3" />
                      Open in Memory Journal
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() =>
                        onOpenFileInCanvas(
                          activeCitation.citation,
                          activeCitation.fileContent,
                          activeCitation.fileRelPath
                        )
                      }
                      className="px-2 py-1 rounded-lg bg-amber-500/15 hover:bg-amber-500/25 border border-amber-400/30 text-amber-200 text-[10.5px] font-medium inline-flex items-center gap-1"
                    >
                      <ExternalLink className="w-3 h-3" />
                      Open in Canvas
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={onCloseCitation}
                    title="Close source preview"
                    className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                  >
                    <X className="w-3.5 h-3.5" />
                  </button>
                </div>
              </div>

              {activeCitation.loading ? (
                <div className="py-4 flex items-center justify-center gap-2 text-[11px] text-[var(--text-muted)]">
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  Loading source context...
                </div>
              ) : activeCitation.citation.source_type === "memory" ? (
                <div className="space-y-2">
                  <div className="p-2.5 rounded-lg bg-black/30 border border-white/10 space-y-1">
                    <div className="font-mono text-[10px] text-emerald-300 flex flex-wrap gap-2">
                      <span>{String(replayMem?.category || activeCitation.citation.category || "memory")}</span>
                      {Boolean(replayMem?.provenance) && <span>• {String(replayMem?.provenance)}</span>}
                      {typeof replayMem?.importance === "number" && <span>• imp {replayMem.importance}/10</span>}
                    </div>
                    <p className="text-[11px] text-[var(--text-primary)] leading-relaxed whitespace-pre-wrap break-words">
                      {String(replayMem?.content || activeCitation.citation.snippet || "")}
                    </p>
                  </div>
                  {replaySteps.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                        Reasoning Trace ({replaySteps.length})
                      </div>
                      {replaySteps.slice(0, 4).map((st, idx) => (
                        <div
                          key={idx}
                          className="px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-secondary)]"
                        >
                          <span className="text-emerald-300">{String(st.label || st.kind || "step")}:</span>{" "}
                          {String(st.detail || "").slice(0, 160)}
                        </div>
                      ))}
                    </div>
                  )}
                  {activeCitation.error && (
                    <div className="text-[10px] text-[var(--text-muted)] font-mono">
                      Showing snippet fallback ({activeCitation.error})
                    </div>
                  )}
                </div>
              ) : previewLines.length > 0 ? (
                <pre className="p-2.5 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] max-h-56">
                  {previewLines.map((ln) => (
                    <div
                      key={ln.lineNo}
                      className={`flex gap-3 px-1 rounded ${
                        ln.cited ? "bg-amber-500/20 text-amber-100" : "text-[var(--text-secondary)]"
                      }`}
                    >
                      <span className="w-8 text-right select-none text-[var(--text-muted)] shrink-0">
                        {ln.lineNo}
                      </span>
                      <span className="whitespace-pre">{ln.text}</span>
                    </div>
                  ))}
                </pre>
              ) : (
                <div className="space-y-1">
                  <pre className="p-2.5 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] text-[var(--text-secondary)] whitespace-pre-wrap break-words max-h-48">
                    {activeCitation.citation.snippet || activeCitation.citation.content || "No snippet available."}
                  </pre>
                  {activeCitation.error && (
                    <div className="text-[10px] text-[var(--text-muted)] font-mono">
                      Showing retrieved snippet ({activeCitation.error})
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

const ACTIVITY_CATEGORY_META: Record<
  Exclude<ActivityCategory, "all">,
  { label: string; pill: string; dot: string }
> = {
  self_rag: { label: "Self-RAG", pill: "bg-amber-500/15 text-amber-300 border-amber-400/30", dot: "bg-amber-400" },
  steward: { label: "Steward", pill: "bg-cyan-500/15 text-cyan-300 border-cyan-400/30", dot: "bg-cyan-400" },
  memory: { label: "Memory", pill: "bg-emerald-500/15 text-emerald-300 border-emerald-400/30", dot: "bg-emerald-400" },
  tool: { label: "Tool", pill: "bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/30", dot: "bg-[var(--accent)]" },
};

function formatActivityTime(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "--:--:--";
  try {
    return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch {
    return "--:--:--";
  }
}

export function CommandCenterView() {
  const setNav = useWorkbenchStore((s) => s.setNav);
  const setCapabilitiesTab = useWorkbenchStore((s) => s.setCapabilitiesTab);
  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const openCelestiaTab = useWorkbenchStore((s) => s.openCelestiaTab);
  const setCouncilMode = useWorkbenchStore((s) => s.setCouncilMode);
  const openSettingsModal = useWorkbenchStore((s) => s.openSettingsModal);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const refreshCheckpoints = useWorkbenchStore((s) => s.refreshCheckpoints);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);

  const [data, setData] = useState<CommandCenterOverview | null>(null);
  const [foresight, setForesight] = useState<ForesightPrediction[]>([]);
  const [vitality, setVitality] = useState<OuroborosOverview | null>(null);
  const [shadesStatus, setShadesStatus] = useState<ShadesStatusResponse | null>(null);
  const [steward, setSteward] = useState<StewardStatusResponse | null>(null);
  const [userTwin, setUserTwin] = useState<UserTwinStatusResponse | null>(null);
  const [stewardBusy, setStewardBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [snapBusy, setSnapBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [activityEvents, setActivityEvents] = useState<ActivityFeedItem[]>([]);
  const [activityFilter, setActivityFilter] = useState<ActivityCategory>("all");
  const [selectedActivityId, setSelectedActivityId] = useState<string | null>(null);
  const [streamState, setStreamState] = useState<"connecting" | "live" | "reconnecting" | "paused">("connecting");
  const [feedPaused, setFeedPaused] = useState(false);
  const [liveSelfRag, setLiveSelfRag] = useState<Record<string, unknown> | null>(null);
  const [brainStats, setBrainStats] = useState<Record<string, number> | null>(null);
  const [ragTraces, setRagTraces] = useState<RAGTraceItem[]>([]);
  const [ragPanelCollapsed, setRagPanelCollapsed] = useState(false);
  const [expandedTraceIds, setExpandedTraceIds] = useState<Record<string, boolean>>({});
  const [activeCitation, setActiveCitation] = useState<CitationPreviewState | null>(null);

  const hydrateRagTracesFromSnapshot = useCallback((snap: ActivitySnapshotPayload) => {
    if (Array.isArray(snap.rag_traces)) {
      setRagTraces(snap.rag_traces);
      return;
    }
    if (Array.isArray(snap.events)) {
      let next: RAGTraceItem[] = [];
      for (const ev of snap.events) {
        next = applyActivityEventToRagTraces(next, ev);
      }
      setRagTraces(next);
    }
  }, []);

  const fetchActivitySnapshot = useCallback(async () => {
    try {
      const res = await fetch("/api/command-center/activity?limit=50");
      if (!res.ok) return;
      const snap = (await res.json()) as ActivitySnapshotPayload;
      if (Array.isArray(snap.events)) setActivityEvents(snap.events);
      if (snap.self_rag && typeof snap.self_rag === "object") setLiveSelfRag(snap.self_rag);
      if (snap.brain_stats && typeof snap.brain_stats === "object") setBrainStats(snap.brain_stats);
      hydrateRagTracesFromSnapshot(snap);
    } catch {
      // ignore transient fetch errors
    }
  }, [hydrateRagTracesFromSnapshot]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [res, fRes, vRes, shRes, stRes, utRes] = await Promise.all([
        api.commandCenterOverview(),
        api.celestiaForesight(activeWorkspace, 3).catch(() => ({ predictions: [] })),
        api.ouroborosOverview().catch(() => null),
        api.shadesStatus().catch(() => null),
        api.stewardStatus().catch(() => null),
        api.userTwinStatus().catch(() => null),
        fetchActivitySnapshot(),
      ]);
      setData(res);
      setForesight(fRes.predictions || []);
      setVitality(vRes);
      setShadesStatus(shRes);
      setSteward(stRes?.status ?? null);
      setUserTwin(utRes?.status ?? null);
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [activeWorkspace]);

  const actForesight = async (pred: ForesightPrediction, accepted: boolean) => {
    void api
      .celestiaForesightFeedback({ prediction_id: pred.id, action_kind: pred.action_kind, accepted })
      .catch(() => {});
    if (accepted) {
      if (pred.prompt_payload) injectComposerPrompt(pred.prompt_payload);
      else setNav("celestia");
    } else {
      setForesight((prev) => prev.filter((p) => p.id !== pred.id));
    }
  };

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (feedPaused) {
      setStreamState("paused");
      return;
    }
    let closed = false;
    let hasSnapshot = false;
    setStreamState("connecting");
    const es = new EventSource("/api/command-center/activity/stream?limit=50");

    const onSnapshot = (ev: MessageEvent) => {
      if (closed) return;
      try {
        const snap = JSON.parse(String(ev.data || "{}")) as ActivitySnapshotPayload;
        hasSnapshot = true;
        if (Array.isArray(snap.events)) setActivityEvents(snap.events);
        if (snap.self_rag && typeof snap.self_rag === "object") setLiveSelfRag(snap.self_rag);
        if (snap.brain_stats && typeof snap.brain_stats === "object") setBrainStats(snap.brain_stats);
        hydrateRagTracesFromSnapshot(snap);
        setStreamState("live");
      } catch {
        // ignore malformed snapshot
      }
    };

    const onActivity = (ev: MessageEvent) => {
      if (closed) return;
      try {
        const item = JSON.parse(String(ev.data || "{}")) as ActivityFeedItem;
        if (!item || !item.id) return;
        setActivityEvents((prev) => {
          const idx = prev.findIndex((p) => p.id === item.id);
          if (idx >= 0) {
            const next = prev.slice();
            next[idx] = item;
            return next.sort((a, b) => b.ts - a.ts).slice(0, 80);
          }
          return [item, ...prev].slice(0, 80);
        });
        if (item.category === "self_rag" && item.topic !== "indexer.progress") {
          setRagTraces((prev) => applyActivityEventToRagTraces(prev, item));
          const details = (item.details || {}) as Record<string, unknown>;
          const tid = String(details.trace_id || item.id || "").trim();
          const stg = String(details.stage || "").toLowerCase();
          if (tid && (stg === "retrieval_start" || stg === "chunks_fetched" || item.topic.endsWith("retrieval_start") || item.topic.endsWith("chunks_fetched"))) {
            setExpandedTraceIds((prev) => (prev[tid] === false ? prev : { ...prev, [tid]: true }));
          }
        }
        setStreamState("live");
      } catch {
        // ignore malformed event
      }
    };

    es.addEventListener("snapshot", onSnapshot as EventListener);
    es.addEventListener("activity", onActivity as EventListener);
    es.onopen = () => {
      if (!closed) setStreamState("live");
    };
    es.onerror = () => {
      if (closed) return;
      setStreamState("reconnecting");
      if (!hasSnapshot) void fetchActivitySnapshot();
    };

    return () => {
      closed = true;
      es.removeEventListener("snapshot", onSnapshot as EventListener);
      es.removeEventListener("activity", onActivity as EventListener);
      es.close();
    };
  }, [feedPaused, fetchActivitySnapshot, hydrateRagTracesFromSnapshot]);

  const handleOpenCitation = useCallback(
    async (citation: RAGCitationItem) => {
      setRagPanelCollapsed(false);
      setActiveCitation({
        citation,
        loading: true,
        error: null,
        fileContent: null,
        fileRelPath: "",
        memoryReplay: null,
      });
      if (citation.source_type === "memory") {
        const mid = citation.memory_id;
        if (mid === undefined || mid === null || !Number.isFinite(Number(mid)) || Number(mid) <= 0) {
          setActiveCitation((prev) =>
            prev && prev.citation === citation ? { ...prev, loading: false, error: "no memory ID" } : prev
          );
          return;
        }
        try {
          const res = await fetch(`/api/memory/replay/${encodeURIComponent(String(mid))}`);
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const payload = (await res.json()) as Record<string, unknown>;
          setActiveCitation((prev) =>
            prev && prev.citation === citation ? { ...prev, loading: false, memoryReplay: payload } : prev
          );
        } catch (err) {
          setActiveCitation((prev) =>
            prev && prev.citation === citation
              ? { ...prev, loading: false, error: err instanceof Error ? err.message : "memory unavailable" }
              : prev
          );
        }
        return;
      }

      const fp = String(citation.file_path || "").trim();
      if (!fp) {
        setActiveCitation((prev) =>
          prev && prev.citation === citation ? { ...prev, loading: false, error: "no file path" } : prev
        );
        return;
      }
      try {
        const res = await api.workspaceFile(fp, activeWorkspace);
        if (!res.exists) {
          setActiveCitation((prev) =>
            prev && prev.citation === citation ? { ...prev, loading: false, error: "file not found in workspace" } : prev
          );
          return;
        }
        setActiveCitation((prev) =>
          prev && prev.citation === citation
            ? { ...prev, loading: false, fileContent: res.content || "", fileRelPath: res.rel_path || fp }
            : prev
        );
      } catch (err) {
        setActiveCitation((prev) =>
          prev && prev.citation === citation
            ? { ...prev, loading: false, error: err instanceof Error ? err.message : "outside workspace" }
            : prev
        );
      }
    },
    [activeWorkspace]
  );

  const handleOpenFileInCanvas = useCallback(
    (citation: RAGCitationItem, content: string | null, relPath: string) => {
      const fp = relPath || String(citation.file_path || "source.txt");
      const lang = extToArtifactLang(fp);
      setNav("chat");
      openArtifact(
        {
          id: `rag:${fp}:${citation.start_line ?? 1}`,
          kind: lang === "html" ? "html" : lang === "markdown" ? "markdown" : "code",
          title: fp.split(/[\\/]/).pop() || fp,
          language: lang,
          file_path: fp,
          content: content !== null ? content : String(citation.snippet || citation.content || ""),
        },
        "code"
      );
    },
    [openArtifact, setNav]
  );

  const jumpToMemoryJournal = useCallback(
    (payload: MemoryJournalJumpPayload | null) => {
      if (!payload) {
        setNav("memory");
        return;
      }
      try {
        window.history.replaceState(
          buildMemoryJournalJumpHistoryState(window.history.state, payload),
          "",
          buildMemoryJournalJumpUrl(window.location.href, payload)
        );
      } catch {
        // ignore history API errors in restricted environments
      }
      try {
        window.sessionStorage.setItem(MEMORY_JOURNAL_JUMP_STORAGE_KEY, JSON.stringify(payload));
      } catch {
        // ignore storage quota errors
      }
      window.dispatchEvent(
        new CustomEvent<MemoryJournalJumpPayload>(MEMORY_JOURNAL_JUMP_EVENT, { detail: payload })
      );
      setNav("memory");
    },
    [setNav]
  );

  const activeMissions = (data?.missions || []).filter((m) => String(m.status).toLowerCase() === "active").length;
  const forgedCount = (data?.forged_tools || []).length;
  const fixesCount = Number(data?.experience_stats?.total_fixes ?? 0);
  const nodesCount = Number(data?.experience_stats?.total_nodes ?? 0);
  const ragChunks = Number(
    liveSelfRag?.chunks ??
      liveSelfRag?.total_chunks ??
      data?.knowledge_status?.chunks ??
      data?.knowledge_status?.total_chunks ??
      data?.knowledge_status?.chunk_count ??
      0
  );
  const ragFiles = Number(
    liveSelfRag?.files ??
      liveSelfRag?.total_files ??
      data?.knowledge_status?.files ??
      data?.knowledge_status?.total_files ??
      data?.knowledge_status?.file_count ??
      0
  );
  const ckptCount = (data?.checkpoints || []).length;
  const findings = data?.findings || [];
  const recentFixes = data?.recent_fixes || [];
  const activityCounts = activityEvents.reduce(
    (acc, ev) => {
      acc.all += 1;
      if (ev.category in acc) acc[ev.category] += 1;
      return acc;
    },
    { all: 0, self_rag: 0, steward: 0, memory: 0, tool: 0 }
  );
  const filteredActivity =
    activityFilter === "all" ? activityEvents : activityEvents.filter((ev) => ev.category === activityFilter);
  const selectedActivity = activityEvents.find((ev) => ev.id === selectedActivityId) || null;
  const selectedChunks = Array.isArray(selectedActivity?.details?.chunks)
    ? (selectedActivity.details.chunks as Array<Record<string, unknown>>)
    : [];

  const createQuickSnapshot = async () => {
    setSnapBusy(true);
    try {
      await api.createCheckpoint({
        workspace: activeWorkspace || undefined,
        label: `Cockpit snapshot ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`,
        source: "command_center",
      });
      await Promise.all([load(), refreshCheckpoints()]);
      setToast("Workspace checkpoint saved.");
      window.setTimeout(() => setToast(null), 2200);
    } catch (e) {
      setToast(e instanceof Error ? e.message : "Snapshot failed");
    } finally {
      setSnapBusy(false);
    }
  };

  const ackFinding = async (f: MissionFinding) => {
    await api.ackMissionFinding(f.id).catch(() => {});
    await load();
  };

  const flashToast = (msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(null), 2400);
  };

  const runStewardSweep = async () => {
    setStewardBusy(true);
    try {
      const res = await api.stewardSweep({ kind: "all", workspace_path: activeWorkspace || undefined, force: true });
      if (res.status) setSteward(res.status);
      flashToast("Steward sweep completed on Key-2.");
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Steward sweep failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const toggleStewardFlag = async (
    key:
      | "enabled"
      | "auto_quarantine_temp"
      | "auto_reap_orphans"
      | "ghost_shift_enabled"
      | "visual_struggle_enabled"
      | "auto_apply_verified_patches"
  ) => {
    if (!steward) return;
    try {
      const res = await api.stewardConfigure({ [key]: !Boolean(steward.config[key]) });
      setSteward(res.status);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Update failed");
    }
  };

  const actUserTwinRule = async (action: "pin" | "unpin" | "forget", id: string) => {
    try {
      const res = await api.userTwinManage({ action, id });
      setUserTwin(res.status);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "User Twin update failed");
    }
  };

  const resolveStewardProposal = async (id: string, approve: boolean) => {
    setStewardBusy(true);
    try {
      if (approve) await api.stewardApproveProposal(id);
      else await api.stewardDismissProposal(id);
      const st = await api.stewardStatus();
      setSteward(st.status);
      flashToast(approve ? "Proposal applied." : "Proposal dismissed (threshold raised).");
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Action failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const undoStewardAction = async (id: string) => {
    setStewardBusy(true);
    try {
      const res = await api.stewardUndoAction(id);
      const st = await api.stewardStatus();
      setSteward(st.status);
      flashToast(`Restored ${(res.restored || []).length} file(s).`);
    } catch (e) {
      flashToast(e instanceof Error ? e.message : "Undo failed");
    } finally {
      setStewardBusy(false);
    }
  };

  const ackStewardHandover = async (resumePrompt?: string) => {
    await api.stewardAckHandover().catch(() => {});
    const st = await api.stewardStatus().catch(() => null);
    if (st) setSteward(st.status);
    if (resumePrompt) injectComposerPrompt(resumePrompt);
  };

  const openFindingArtifact = (f: MissionFinding) => {
    setNav("chat");
    openArtifact(
      {
        id: `finding:${f.id}`,
        kind: f.artifact_html ? "html" : "markdown",
        title: f.title,
        language: f.artifact_html ? "html" : "markdown",
        file_path: "",
        content: f.artifact_html || `# ${f.title}\n\n${f.summary}`,
      },
      "preview"
    );
  };

  const kpis = [
    {
      label: "Active Missions",
      value: activeMissions,
      sub: `${(data?.missions || []).length} total`,
      icon: Orbit,
      accent: "text-[var(--accent)]",
      onClick: () => setNav("runs"),
    },
    {
      label: "Forged Tools",
      value: forgedCount,
      sub: "Hot-loaded live",
      icon: Hammer,
      accent: "text-[var(--accent-2)]",
      onClick: () => {
        setCapabilitiesTab("forge");
        setNav("capabilities");
      },
    },
    {
      label: "Fixes & Graph",
      value: `${fixesCount} / ${nodesCount}`,
      sub: "Fixes • Entities",
      icon: Network,
      accent: "text-[var(--ok)]",
      onClick: () => setNav("memory"),
    },
    {
      label: "RAG Chunks",
      value: ragChunks,
      sub: `${ragFiles} files`,
      icon: Database,
      accent: "text-[var(--warn)]",
      onClick: () => setNav("memory"),
    },
    {
      label: "Checkpoints",
      value: ckptCount,
      sub: "Time-travel ready",
      icon: History,
      accent: "text-[var(--accent)]",
      onClick: () => void createQuickSnapshot(),
    },
  ];

  const superpowers = [
    {
      title: "Deep Research",
      desc: "Multi-query web research with cited interactive HTML report in Canvas.",
      icon: Globe,
      onClick: () => injectComposerPrompt("Run deep research on: "),
    },
    {
      title: "Multi-Agent Team",
      desc: "Orchestrate Architect, Coder, Reviewer & Tester specialists in parallel.",
      icon: Users,
      onClick: () => setNav("runs"),
    },
    {
      title: "Multi-Model Council",
      desc: "3-seat parallel deliberation, adversarial critique & Decision Matrix.",
      icon: Scale,
      onClick: () => {
        setCouncilMode(true);
        setNav("chat");
      },
    },
    {
      title: "New Autonomous Mission",
      desc: "Persistent background goal with evolving scratchpad & findings feed.",
      icon: Orbit,
      onClick: () => setNav("runs"),
    },
    {
      title: "Forge New Tool",
      desc: "Write, self-test, and hot-load permanent Python tools live.",
      icon: Wrench,
      onClick: () => {
        setCapabilitiesTab("forge");
        setNav("capabilities");
      },
    },
    {
      title: "Snapshot Workspace",
      desc: "Capture an instant content-addressed checkpoint for 1-click rollback.",
      icon: Camera,
      onClick: () => void createQuickSnapshot(),
    },
    {
      title: "App Studio",
      desc: "Launch persistent interactive Mini-Apps built by Kiri with saved state.",
      icon: LayoutGrid,
      onClick: () => {
        setCapabilitiesTab("apps");
        setNav("capabilities");
      },
    },
    {
      title: "Photographic Recall",
      desc: "Search past windows, browser tabs, terminal logs, and clipboard vault.",
      icon: Clock,
      onClick: () => setNav("memory"),
    },
    {
      title: "Goal Planner & Analytics",
      desc: "Decompose milestone DAG plans and track LLM cost, TTFT & cache hit rate.",
      icon: BarChart3,
      onClick: () => setNav("runs"),
    },
    {
      title: "Phone / Remote Bridge",
      desc: "Scan LAN QR code for Kiri Mobile PWA or pair Telegram & Discord alerts.",
      icon: Smartphone,
      onClick: () => openSettingsModal("remote"),
    },
  ];

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header */}
      <div className="px-6 py-3.5 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-2.5">
          <Sparkles className="w-4 h-4 text-[var(--accent)]" />
          <h2 className="text-sm font-semibold tracking-tight text-[var(--text-primary)]">
            Kiri APEX Command Center
          </h2>
          <span className="px-2 py-0.5 rounded-full text-[10px] font-mono bg-[var(--accent-soft)] text-[var(--accent)]">
            LIVE COCKPIT
          </span>
        </div>
        <div className="flex items-center gap-2">
          {toast && (
            <span className="px-2.5 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] text-[11px] font-medium">
              {toast}
            </span>
          )}
          <button
            type="button"
            onClick={() => void load()}
            className="h-7 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-xs inline-flex items-center gap-1.5"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-6 space-y-6">
        {/* Live Intelligence KPI Strip */}
        <section aria-label="Live Intelligence KPIs" className="grid grid-cols-2 md:grid-cols-5 gap-3">
          {kpis.map((k) => {
            const Icon = k.icon;
            return (
              <button
                key={k.label}
                type="button"
                onClick={k.onClick}
                className="p-4 rounded-2xl glass-card hover:border-[var(--accent)]/50 text-left transition space-y-2"
              >
                <div className="flex items-center justify-between text-[11px] text-[var(--text-muted)]">
                  <span>{k.label}</span>
                  <Icon className={`w-4 h-4 ${k.accent}`} />
                </div>
                <div className="text-2xl font-bold font-mono tracking-tight text-[var(--text-primary)]">
                  {k.value}
                </div>
                <div className="text-[10.5px] text-[var(--text-secondary)]">{k.sub}</div>
              </button>
            );
          })}
        </section>

        {/* Live Self-RAG Trace & Source Citations Panel */}
        <RAGTracePanel
          traces={ragTraces}
          streamState={streamState}
          collapsed={ragPanelCollapsed}
          onToggleCollapse={() => setRagPanelCollapsed((c) => !c)}
          expandedIds={expandedTraceIds}
          onToggleTrace={(tid) =>
            setExpandedTraceIds((prev) => ({
              ...prev,
              [tid]: !(prev[tid] ?? true),
            }))
          }
          activeCitation={activeCitation}
          onOpenCitation={(cit) => void handleOpenCitation(cit)}
          onCloseCitation={() => setActiveCitation(null)}
          onOpenFileInCanvas={handleOpenFileInCanvas}
          onOpenMemoryJournal={jumpToMemoryJournal}
        />

        {/* Live Self-RAG & Activity Feed (Event-Driven SSE) */}
        <section
          aria-label="Live Self-RAG and Activity Feed"
          className="p-4 rounded-2xl glass-card border-[var(--accent)]/25 space-y-3 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className={`w-2 h-2 rounded-full ${
                  streamState === "live"
                    ? "bg-emerald-400 animate-pulse"
                    : streamState === "reconnecting"
                    ? "bg-amber-400 animate-pulse"
                    : "bg-[var(--text-muted)]"
                }`}
              />
              <Activity className="w-4 h-4 text-[var(--accent)]" />
              <span className="font-semibold text-[var(--text-primary)]">Live Self-RAG &amp; Activity Feed</span>
              <span
                className={`px-2 py-0.5 rounded-full text-[10px] font-mono border ${
                  streamState === "live"
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/30"
                    : streamState === "reconnecting"
                    ? "bg-amber-500/15 text-amber-300 border-amber-400/30"
                    : "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                }`}
              >
                {streamState === "live"
                  ? "LIVE SSE"
                  : streamState === "reconnecting"
                  ? "RECONNECTING"
                  : streamState === "paused"
                  ? "PAUSED"
                  : "CONNECTING"}
              </span>
              <span className="font-mono text-[10.5px] text-[var(--text-muted)]">
                RAG {ragChunks} chunks • {ragFiles} files
                {typeof brainStats?.tool_calls_executed === "number"
                  ? ` • Tools: ${brainStats.tool_calls_executed}`
                  : ""}
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setFeedPaused((p) => !p)}
                className="px-2.5 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[10.5px] font-medium inline-flex items-center gap-1"
              >
                {feedPaused ? <Play className="w-3 h-3" /> : <Pause className="w-3 h-3" />}
                {feedPaused ? "Resume" : "Pause"}
              </button>
              <button
                type="button"
                onClick={() => void fetchActivitySnapshot()}
                className="px-2.5 py-1 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[10.5px] font-medium inline-flex items-center gap-1"
              >
                <RefreshCw className="w-3 h-3" />
                Sync
              </button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                ["all", "All"],
                ["self_rag", "Self-RAG"],
                ["steward", "Steward"],
                ["memory", "Memory"],
                ["tool", "Tools"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setActivityFilter(key)}
                className={`px-2.5 py-1 rounded-lg text-[10.5px] font-medium border transition ${
                  activityFilter === key
                    ? "bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/40"
                    : "bg-[var(--bg-base)] text-[var(--text-muted)] border-[var(--border-subtle)] hover:text-[var(--text-primary)]"
                }`}
              >
                {label} <span className="font-mono opacity-80">({activityCounts[key]})</span>
              </button>
            ))}
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-5 gap-3">
            <div className="lg:col-span-3 max-h-80 overflow-y-auto space-y-1.5 pr-1">
              {filteredActivity.length === 0 ? (
                <div className="p-6 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-center text-[11px] text-[var(--text-muted)]">
                  No activity events in this view yet. Self-RAG retrievals, steward actions, memory writes, and tool calls stream here live.
                </div>
              ) : (
                filteredActivity.map((ev) => {
                  const meta = ACTIVITY_CATEGORY_META[ev.category] || ACTIVITY_CATEGORY_META.tool;
                  const active = ev.id === selectedActivityId;
                  const statusCls =
                    ev.status === "error"
                      ? "bg-[var(--danger)]"
                      : ev.status === "running" || ev.status === "pending"
                      ? "bg-amber-400"
                      : "bg-emerald-400";
                  const memJump = buildMemoryJournalJumpFromActivity(ev);
                  return (
                    <div
                      key={ev.id}
                      role="button"
                      tabIndex={0}
                      onClick={() => setSelectedActivityId(ev.id)}
                      onKeyDown={(e) => {
                        if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) {
                          e.preventDefault();
                          setSelectedActivityId(ev.id);
                        }
                      }}
                      className={`w-full p-2.5 rounded-xl border text-left transition space-y-1 cursor-pointer ${
                        active
                          ? "bg-[var(--accent-soft)]/50 border-[var(--accent)]/60"
                          : "bg-[var(--bg-base)] border-[var(--border-subtle)] hover:border-[var(--accent)]/40"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${statusCls}`} />
                          <span className={`px-1.5 py-0 rounded border text-[9.5px] font-mono shrink-0 ${meta.pill}`}>
                            {meta.label}
                          </span>
                          <span className="font-semibold text-[var(--text-primary)] truncate">{ev.title}</span>
                        </div>
                        <span className="font-mono text-[10px] text-[var(--text-muted)] shrink-0">
                          {formatActivityTime(ev.ts)}
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-2">
                        <div className="text-[11px] text-[var(--text-secondary)] truncate min-w-0">{ev.summary}</div>
                        {memJump && (
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              jumpToMemoryJournal(memJump);
                            }}
                            className="px-2 py-0.5 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10px] font-medium inline-flex items-center gap-1 shrink-0 transition"
                            title="Open in Memory Journal"
                          >
                            <ExternalLink className="w-2.5 h-2.5" />
                            Open in Memory Journal
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            <div className="lg:col-span-2 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] p-3 max-h-80 overflow-y-auto space-y-2.5">
              {!selectedActivity ? (
                <div className="h-full min-h-[12rem] flex flex-col items-center justify-center text-center text-[11px] text-[var(--text-muted)] gap-1.5 px-3">
                  <Terminal className="w-4 h-4 opacity-60" />
                  <span>Click any activity entry to inspect its Self-RAG chunks, metadata, and JSON payload.</span>
                </div>
              ) : (
                <>
                  <div className="flex items-start justify-between gap-2">
                    <div className="space-y-1 min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={`px-1.5 py-0 rounded border text-[9.5px] font-mono ${
                            (ACTIVITY_CATEGORY_META[selectedActivity.category] || ACTIVITY_CATEGORY_META.tool).pill
                          }`}
                        >
                          {(ACTIVITY_CATEGORY_META[selectedActivity.category] || ACTIVITY_CATEGORY_META.tool).label}
                        </span>
                        <span className="px-1.5 py-0 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[9.5px] font-mono uppercase text-[var(--text-secondary)]">
                          {selectedActivity.status}
                        </span>
                      </div>
                      <div className="font-semibold text-[var(--text-primary)] break-words">
                        {selectedActivity.title}
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {buildMemoryJournalJumpFromActivity(selectedActivity) && (
                        <button
                          type="button"
                          onClick={() =>
                            jumpToMemoryJournal(buildMemoryJournalJumpFromActivity(selectedActivity))
                          }
                          className="px-2 py-0.5 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10px] font-medium inline-flex items-center gap-1 shrink-0 transition"
                          title="Open in Memory Journal"
                        >
                          <ExternalLink className="w-2.5 h-2.5" />
                          Open in Memory Journal
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setSelectedActivityId(null)}
                        title="Close detail"
                        className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] shrink-0"
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>

                  <div className="text-[10px] font-mono text-[var(--text-muted)] flex flex-wrap gap-x-2 gap-y-0.5">
                    <span>{selectedActivity.topic}</span>
                    <span>•</span>
                    <span>{selectedActivity.source}</span>
                    <span>•</span>
                    <span>{selectedActivity.iso_ts}</span>
                  </div>

                  <p className="text-[11px] text-[var(--text-secondary)] leading-relaxed break-words">
                    {selectedActivity.summary}
                  </p>

                  {selectedChunks.length > 0 && (
                    <div className="space-y-1.5 pt-1 border-t border-[var(--border-subtle)]">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-amber-300">
                        Retrieved Chunks ({selectedChunks.length})
                      </div>
                      {selectedChunks.map((ch, idx) => {
                        const fp = String(ch.file_path || "");
                        const sl = ch.start_line ?? 1;
                        const el = ch.end_line ?? sl;
                        const sym = String(ch.symbol || "");
                        const score = typeof ch.score === "number" ? ch.score.toFixed(3) : "";
                        const snippet = String(ch.snippet || ch.content || "").slice(0, 260);
                        const chunkJump = buildMemoryJournalJumpFromChunk(ch as RAGTraceChunk);
                        return (
                          <div
                            key={`${fp}:${String(sl)}:${idx}`}
                            role="button"
                            tabIndex={0}
                            onClick={() =>
                              void handleOpenCitation(deriveCitationFromChunk(ch as RAGTraceChunk, idx + 1))
                            }
                            onKeyDown={(e) => {
                              if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) {
                                e.preventDefault();
                                void handleOpenCitation(deriveCitationFromChunk(ch as RAGTraceChunk, idx + 1));
                              }
                            }}
                            className="w-full p-2 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-amber-400/50 text-left transition space-y-1 cursor-pointer"
                          >
                            <div className="flex items-center justify-between gap-2 font-mono text-[9.5px]">
                              <span className="text-amber-200 truncate" title={fp}>
                                {fp.split(/[\\/]/).pop() || fp}:{String(sl)}-{String(el)}
                                {sym ? ` (${sym})` : ""}
                              </span>
                              <div className="inline-flex items-center gap-1.5 shrink-0">
                                {chunkJump && (
                                  <button
                                    type="button"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      jumpToMemoryJournal(chunkJump);
                                    }}
                                    className="px-2 py-0.5 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10px] font-sans font-medium inline-flex items-center gap-1 shrink-0 transition"
                                    title="Open in Memory Journal"
                                  >
                                    <ExternalLink className="w-2.5 h-2.5" />
                                    Open in Memory Journal
                                  </button>
                                )}
                                {score && <span className="text-[var(--text-muted)] shrink-0">{score}</span>}
                              </div>
                            </div>
                            {snippet && (
                              <pre className="text-[9.5px] font-mono text-[var(--text-secondary)] whitespace-pre-wrap break-words max-h-20 overflow-hidden">
                                {snippet}
                              </pre>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  <div className="space-y-1 pt-1 border-t border-[var(--border-subtle)]">
                    <div className="text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      Payload Details
                    </div>
                    <pre className="p-2 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] text-[var(--text-secondary)] max-h-44 whitespace-pre-wrap break-words">
                      {JSON.stringify(selectedActivity.details, null, 2)}
                    </pre>
                  </div>
                </>
              )}
            </div>
          </div>
        </section>

        {/* Throne of Celestia — Five Shades Strip (v11) */}
        {shadesStatus && (
          <section
            aria-label="Throne of Celestia Five Shades Strip"
            className="p-4 rounded-2xl border border-amber-500/30 bg-[#0b0c12] flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex items-center gap-3">
              <EntityMedallion entityId="heavenly_principles" size="md" mood="sovereign_pride" />
              <div>
                <div className="text-xs font-bold text-amber-300">Throne of Celestia — Six Shades</div>
                <div className="text-[10.5px] text-[var(--text-muted)]">
                  Auto-Tribunal {shadesStatus.auto_tribunal ? "ON" : "OFF"} • {shadesStatus.edicts?.length ?? 0} edicts • Soft Caps via Gremory
                </div>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {["reason", "space", "time", "life", "death", "economy"].map((sid) => {
                const sh = shadesStatus.shades?.[sid];
                if (!sh) return null;
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => openCelestiaTab("throne", sid)}
                    className="px-2.5 py-1.5 rounded-xl bg-white/[0.03] hover:bg-white/[0.08] border border-white/10 inline-flex items-center gap-2 text-left transition"
                  >
                    <EntityMedallion entityId={sid} size="sm" status={sh.status} mood={sh.mood_state} />
                    <div className="text-[10px] leading-tight">
                      <div className="font-semibold" style={{ color: sh.accent }}>{sh.name}</div>
                      <div className="text-[var(--text-muted)]">{sh.status} • {sh.merit_score}</div>
                    </div>
                  </button>
                );
              })}
            </div>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => openCelestiaTab("throne")}
                className="px-2.5 py-1.5 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-400/40 text-amber-200 text-[11px] font-medium"
              >
                Open Throne
              </button>
              <button
                type="button"
                onClick={() => openCelestiaTab("conclaves")}
                className="px-2.5 py-1.5 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[11px]"
              >
                Conclaves
              </button>
            </div>
          </section>
        )}

        {/* Self-Sustaining Vitality Strip (Ouroboros v10) */}
        <section
          aria-label="Self-Sustaining Vitality Strip"
          className="px-4 py-3 rounded-2xl glass-card border-emerald-400/25 flex flex-wrap items-center justify-between gap-3 text-xs"
        >
          <div className="flex flex-wrap items-center gap-4">
            <span className="inline-flex items-center gap-1.5 font-semibold text-emerald-300">
              <HeartPulse className="w-4 h-4" />
              Health {Math.round(Number(vitality?.immune?.health_score ?? 100))}/100
            </span>
            <span className="font-mono text-[11px] text-[var(--text-secondary)]">
              Governor: <strong className="capitalize text-[var(--text-primary)]">{String(vitality?.governor?.mode || "balanced").replace("_", " ")}</strong>
            </span>
            <span className="font-mono text-[11px] text-[var(--text-muted)]">
              Cycles: {vitality?.ouroboros?.total_cycles ?? 0} • Sentinel IQ: {Math.round(Number(vitality?.sentinel?.latest?.score ?? 100))}
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() =>
                void api.immuneHealNow().then(() => {
                  setToast("Immune auto-heal complete.");
                  return load();
                })
              }
              className="px-2.5 py-1 rounded-lg bg-emerald-500/15 text-emerald-300 border border-emerald-400/30 font-semibold text-[11px]"
            >
              Heal
            </button>
            <button
              type="button"
              onClick={() => {
                setCelestiaTab("ouroboros");
                setNav("celestia");
              }}
              className="px-2.5 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-semibold text-[11px] inline-flex items-center gap-1"
            >
              <InfinityIcon className="w-3 h-3" />
              Open Ouroboros
            </button>
          </div>
        </section>

        {/* Autonomous Steward — Subconscious Key-2 Cockpit (Phase 1) */}
        {steward && (
          <section
            aria-label="Autonomous Steward Strip"
            className="p-4 rounded-2xl glass-card border-cyan-400/25 space-y-3 text-xs"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <Shield className="w-4 h-4 text-cyan-300" />
                <span className="font-semibold text-[var(--text-primary)]">
                  Autonomous Steward — Subconscious Key-2 Cockpit
                </span>
                <span
                  className={`px-2 py-0.5 rounded-full text-[10px] font-mono ${
                    steward.enabled
                      ? "bg-emerald-500/15 text-emerald-300 border border-emerald-400/30"
                      : "bg-[var(--bg-panel)] text-[var(--text-muted)] border border-[var(--border-subtle)]"
                  }`}
                >
                  {steward.enabled ? "ACTIVE" : "PAUSED"}
                </span>
                <span className="font-mono text-[10.5px] text-[var(--text-muted)]">
                  {steward.rpm_used}/{steward.config.max_rpm} RPM • {Number(steward.stats?.subconscious_calls_today ?? 0)}/{steward.config.daily_call_cap} today • Regime: {steward.current_regime} • Vagus: {steward.vagus_regime || "baseline"}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {(
                  [
                    ["enabled", "Enabled"],
                    ["auto_quarantine_temp", "Auto-Quarantine Temp"],
                    ["auto_reap_orphans", "Auto-Reap Orphans"],
                    ["ghost_shift_enabled", "Ghost Shift"],
                    ["visual_struggle_enabled", "Visual Guard (120B VL)"],
                    ["auto_apply_verified_patches", "Auto-Apply Patches"],
                  ] as const
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => void toggleStewardFlag(key)}
                    className={`px-2 py-1 rounded-lg text-[10.5px] font-medium border transition ${
                      Boolean(steward.config[key])
                        ? "bg-cyan-500/15 text-cyan-200 border-cyan-400/40"
                        : "bg-[var(--bg-base)] text-[var(--text-muted)] border-[var(--border-subtle)]"
                    }`}
                  >
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  disabled={stewardBusy}
                  onClick={() => void runStewardSweep()}
                  className="px-2.5 py-1 rounded-lg bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-200 border border-cyan-400/40 text-[11px] font-semibold inline-flex items-center gap-1"
                >
                  {stewardBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />}
                  Run Sweep
                </button>
              </div>
            </div>

            {steward.handover && !steward.handover.acked && (
              <div className="p-3 rounded-xl bg-cyan-500/10 border border-cyan-400/30 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="font-semibold text-cyan-200">
                    Morning / Return Handover — {steward.handover.where_you_left_off}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => void ackStewardHandover(steward.handover?.resume_prompt)}
                      className="px-2 py-0.5 rounded bg-cyan-400/25 hover:bg-cyan-400/35 text-cyan-100 text-[10.5px] font-semibold"
                    >
                      Resume in Chat
                    </button>
                    <button
                      type="button"
                      onClick={() => void ackStewardHandover()}
                      className="px-2 py-0.5 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[var(--text-secondary)] text-[10.5px]"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
                <div className="text-[11px] text-[var(--text-secondary)] leading-relaxed">
                  {steward.handover.ghost_shift_summary}
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Ring-1 Proposals ({steward.pending_proposals.length})
                </div>
                {steward.pending_proposals.length === 0 ? (
                  <div className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] text-[var(--text-muted)]">
                    No pending approvals — system is clean.
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {steward.pending_proposals.slice(0, 5).map((p) => {
                      const diffText = typeof p.payload?.unified_diff === "string" ? p.payload.unified_diff : "";
                      const applyLabel = p.kind === "apply_shadow_patch" ? "Apply Tested Patch" : "Apply";
                      return (
                        <div
                          key={p.id}
                          className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-2"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0 space-y-0.5">
                              <div className="font-semibold text-[var(--text-primary)] truncate">{p.title}</div>
                              <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">{p.summary}</div>
                            </div>
                            <div className="flex items-center gap-1 shrink-0">
                              <button
                                type="button"
                                disabled={stewardBusy}
                                onClick={() => void resolveStewardProposal(p.id, true)}
                                className="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-200 border border-emerald-400/30 text-[10.5px] font-semibold"
                              >
                                {applyLabel}
                              </button>
                              <button
                                type="button"
                                disabled={stewardBusy}
                                onClick={() => void resolveStewardProposal(p.id, false)}
                                className="px-2 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-muted)] text-[10.5px]"
                              >
                                Dismiss
                              </button>
                            </div>
                          </div>
                          {diffText && (
                            <details className="text-[10.5px]">
                              <summary className="cursor-pointer text-cyan-300 font-mono">
                                View verified unified diff
                              </summary>
                              <pre className="mt-1.5 p-2 rounded-lg bg-black/40 border border-white/10 overflow-x-auto font-mono text-[10px] text-emerald-200 max-h-44">
                                {diffText}
                              </pre>
                            </details>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              <div className="space-y-1.5">
                <div className="text-[10.5px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  Handled For You ({steward.recent_ledger.length})
                </div>
                {steward.recent_ledger.length === 0 ? (
                  <div className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[11px] text-[var(--text-muted)]">
                    Silent Ring-0 actions (crash checkpoints, indexed docs, quarantined junk) will appear here.
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {steward.recent_ledger.slice(0, 6).map((act) => (
                      <div
                        key={act.id}
                        className="p-2.5 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-2"
                      >
                        <div className="min-w-0 space-y-0.5">
                          <div className="font-medium text-[var(--text-primary)] flex items-center gap-1.5 truncate">
                            <span className="px-1 py-0 rounded text-[9px] font-mono bg-white/10 text-[var(--text-muted)]">
                              R{act.ring}
                            </span>
                            <span className={act.undone ? "line-through text-[var(--text-muted)]" : ""}>{act.title}</span>
                          </div>
                          <div className="text-[10.5px] text-[var(--text-secondary)] truncate">{act.summary}</div>
                        </div>
                        {act.undoable && !act.undone && (
                          <button
                            type="button"
                            disabled={stewardBusy}
                            onClick={() => void undoStewardAction(act.id)}
                            className="px-2 py-0.5 rounded bg-amber-500/15 text-amber-200 border border-amber-400/30 text-[10.5px] font-semibold inline-flex items-center gap-1 shrink-0"
                          >
                            <RotateCcw className="w-2.5 h-2.5" />
                            Undo
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {userTwin && (
              <div className="pt-2 border-t border-[var(--border-subtle)] space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[10.5px]">
                  <span className="font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                    Counterfactual User Twin — Learned Taste &amp; Invariants ({userTwin.rules.length})
                  </span>
                  <span className="font-mono text-[var(--text-secondary)]">
                    First-Shot Survival: {Math.round(Number(userTwin.survival_rate ?? 1) * 100)}% • Patches Verified: {Number(steward.stats?.shadow_patches_verified ?? 0)} • VL Diagnoses: {Number(steward.stats?.visual_diagnoses ?? 0)}
                  </span>
                </div>
                {userTwin.rules.length === 0 ? (
                  <div className="text-[11px] text-[var(--text-muted)]">
                    Passively learns your coding &amp; workflow taste whenever you rewrite Kiri&apos;s edits or correct a turn (guarded by Ronova anti-sycophancy veto).
                  </div>
                ) : (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5">
                    {userTwin.rules.slice(0, 4).map((r) => (
                      <div
                        key={r.id}
                        className="px-2.5 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between gap-2"
                      >
                        <span className="text-[11px] text-[var(--text-primary)] truncate" title={r.text}>
                          {r.pinned ? "📌 " : ""}{r.text}
                        </span>
                        <div className="flex items-center gap-1 shrink-0">
                          <button
                            type="button"
                            onClick={() => void actUserTwinRule(r.pinned ? "unpin" : "pin", r.id)}
                            className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] text-[var(--text-secondary)]"
                          >
                            {r.pinned ? "Unpin" : "Pin"}
                          </button>
                          <button
                            type="button"
                            onClick={() => void actUserTwinRule("forget", r.id)}
                            className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] text-[var(--text-muted)]"
                          >
                            Forget
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </section>
        )}

        {/* Celestia Neural Foresight Strip + Cockpit Banner */}
        <section
          aria-label="Celestia Neural Foresight Strip"
          className="p-4 rounded-2xl glass-card border-amber-400/25 space-y-3"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="inline-flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)]">
              <Eye className="w-4 h-4 text-amber-400" />
              Celestia Neural Foresight
              <span className="px-1.5 py-0.5 rounded-full font-mono text-[10px] bg-amber-500/15 text-amber-300">
                ANTICIPATED NEXT
              </span>
            </div>
            <button
              type="button"
              onClick={() => setNav("celestia")}
              className="px-2.5 py-1 rounded-lg bg-amber-500/15 text-amber-300 border border-amber-400/30 text-[11px] font-semibold inline-flex items-center gap-1 hover:brightness-110"
            >
              <Crown className="w-3 h-3" />
              Open Celestia Cockpit (Ctrl+5)
            </button>
          </div>
          {foresight.length === 0 ? (
            <div className="text-[11.5px] text-[var(--text-secondary)]">
              Launch Celestia Cockpit for Tree-of-Thought reasoning, Evolution Lab, and Red/Blue Adversarial Arena.
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
              {foresight.slice(0, 3).map((pred) => (
                <div
                  key={pred.id}
                  className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex flex-col justify-between gap-2 text-xs"
                >
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)] truncate">{pred.title}</span>
                      <span className="font-mono text-[10px] text-amber-300 shrink-0">
                        {Math.round(pred.confidence * 100)}%
                      </span>
                    </div>
                    <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">{pred.rationale}</div>
                  </div>
                  <div className="flex items-center justify-end gap-1">
                    <button
                      type="button"
                      onClick={() => void actForesight(pred, false)}
                      className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                      title="Dismiss"
                    >
                      <X className="w-3 h-3" />
                    </button>
                    <button
                      type="button"
                      onClick={() => void actForesight(pred, true)}
                      className="px-2 py-0.5 rounded bg-[var(--accent)] text-white text-[10.5px] font-semibold inline-flex items-center gap-1"
                    >
                      <Play className="w-2.5 h-2.5" /> Execute
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* 6 Quick-Launch Superpower Cards */}
        <section className="space-y-2.5">
          <div className="text-[11px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
            Quick-Launch Superpowers
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            {superpowers.map((sp) => {
              const Icon = sp.icon;
              return (
                <button
                  key={sp.title}
                  type="button"
                  disabled={sp.title === "Snapshot Workspace" && snapBusy}
                  onClick={sp.onClick}
                  className="p-4 rounded-2xl glass-card hover:border-[var(--accent)]/60 hover:bg-[var(--bg-hover)] text-left transition group space-y-1.5"
                >
                  <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text-primary)] group-hover:text-[var(--accent)] transition">
                    {sp.title === "Snapshot Workspace" && snapBusy ? (
                      <Loader2 className="w-4 h-4 animate-spin text-[var(--accent)]" />
                    ) : (
                      <Icon className="w-4 h-4 text-[var(--accent)] shrink-0" />
                    )}
                    {sp.title}
                  </div>
                  <div className="text-[11.5px] text-[var(--text-secondary)] leading-relaxed">{sp.desc}</div>
                </button>
              );
            })}
          </div>
        </section>

        {/* Autonomous Findings & System Pulse Grid */}
        <section className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          {/* Left 2 cols: Live Autonomous Findings Feed */}
          <div className="lg:col-span-2 p-4 rounded-2xl glass-card space-y-3">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                <Orbit className="w-3.5 h-3.5 text-[var(--accent)]" />
                Autonomous Mission Findings ({findings.length})
              </div>
              <button
                type="button"
                onClick={() => setNav("runs")}
                className="text-[11px] text-[var(--accent)] hover:underline"
              >
                Manage Missions →
              </button>
            </div>

            {findings.length === 0 ? (
              <div className="py-10 text-center text-xs text-[var(--text-muted)]">
                No autonomous findings yet. Launch a background Mission in Runs to continuously monitor repos, docs, or systems.
              </div>
            ) : (
              <div className="space-y-2">
                {findings.slice(0, 8).map((f) => {
                  const urg = String(f.urgency || "info").toLowerCase();
                  const pillCls =
                    urg === "actionable"
                      ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                      : urg === "important"
                      ? "bg-[var(--warn)]/15 text-[var(--warn)]"
                      : "bg-[var(--accent-soft)] text-[var(--accent)]";
                  return (
                    <div
                      key={String(f.id)}
                      className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-start justify-between gap-3 text-xs"
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className={`px-1.5 py-0.5 rounded text-[10px] font-mono uppercase ${pillCls}`}>
                            {urg}
                          </span>
                          <span className="font-semibold text-[var(--text-primary)]">{f.title}</span>
                        </div>
                        <p className="text-[11.5px] text-[var(--text-secondary)]">{f.summary}</p>
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        <button
                          type="button"
                          onClick={() => openFindingArtifact(f)}
                          className="px-2 py-1 rounded-md bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--accent)] text-[10.5px]"
                        >
                          Open
                        </button>
                        {!f.acknowledged && (
                          <button
                            type="button"
                            onClick={() => void ackFinding(f)}
                            title="Acknowledge finding"
                            className="p-1 rounded-md text-[var(--ok)] hover:bg-[var(--ok)]/15"
                          >
                            <Check className="w-3.5 h-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Right col: System Vitals + Recent Learned Fixes */}
          <div className="space-y-4">
            <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
              <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                <Activity className="w-3.5 h-3.5 text-[var(--ok)]" />
                Workspace &amp; System Pulse
              </div>
              <div className="space-y-1.5 text-[11px] font-mono text-[var(--text-secondary)]">
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Mode</span>
                  <span>{data?.vitals?.trust_mode || "full_auto"}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Active Teams</span>
                  <span>{(data?.active_teams || []).length}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-[var(--text-muted)]">Workflows</span>
                  <span>{(data?.workflows || []).length}</span>
                </div>
                <div className="flex justify-between gap-2">
                  <span className="text-[var(--text-muted)] shrink-0">Workspace</span>
                  <span className="truncate" title={data?.vitals?.workspace || activeWorkspace}>
                    {(data?.vitals?.workspace || activeWorkspace || "default").split(/[\\/]/).filter(Boolean).pop()}
                  </span>
                </div>
              </div>
            </div>

            <div className="p-4 rounded-2xl glass-card space-y-2.5 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-[var(--text-primary)]">Recent Learned Fixes</span>
                <button
                  type="button"
                  onClick={() => setNav("memory")}
                  className="text-[11px] text-[var(--accent)] hover:underline"
                >
                  Graph →
                </button>
              </div>
              {recentFixes.length === 0 ? (
                <div className="text-[11px] text-[var(--text-muted)]">
                  Fixes distilled from tool fail→retry cycles will appear here automatically.
                </div>
              ) : (
                <div className="space-y-1.5">
                  {recentFixes.slice(0, 4).map((fix) => (
                    <div
                      key={fix.id}
                      className="p-2.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="font-mono text-[10.5px] text-[var(--warn)] truncate min-w-0">
                          {fix.error_signature}
                        </div>
                        <button
                          type="button"
                          onClick={() =>
                            jumpToMemoryJournal({
                              entryId: null,
                              tab: "graph",
                              query: fix.error_signature,
                              snippet: fix.winning_fix,
                              source: "command_center_fix",
                              ts: Date.now(),
                            })
                          }
                          className="px-2 py-0.5 rounded-md bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-400/30 text-emerald-200 text-[10px] font-medium inline-flex items-center gap-1 shrink-0 transition"
                          title="Open in Memory Journal"
                        >
                          <ExternalLink className="w-2.5 h-2.5" />
                          Open in Memory Journal
                        </button>
                      </div>
                      <div className="text-[11px] text-[var(--text-secondary)] line-clamp-2">
                        {fix.winning_fix}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
