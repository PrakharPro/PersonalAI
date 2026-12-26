import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Activity,
  BarChart3,
  Camera,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Cpu,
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
  MessageSquare,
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
  Workflow,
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

// --- PURE WARMUP STATUS HELPERS START ---
export type BrainWarmupPhase = "idle" | "warming" | "ready" | "disabled" | "error";

export interface BrainWarmupStatus {
  status: BrainWarmupPhase;
  ready: boolean;
  warming: boolean;
  enabled: boolean;
  cached_count: number;
  max_entries: number;
  populated_count: number;
  total_intents: number;
  processed_intents: number;
  duration_ms: number;
  hit_rate: number;
  exact_hits: number;
  semantic_hits: number;
  misses: number;
  last_error: string;
}

export interface WarmupChipPresentation {
  phase: BrainWarmupPhase;
  label: string;
  title: string;
  shouldPoll: boolean;
  tone: "ready" | "warming" | "muted" | "error";
}

export const WARMUP_POLL_INTERVAL_MS = 1200;
export const WARMUP_MAX_POLL_ATTEMPTS = 24;

function toNonNegInt(raw: unknown): number {
  const n = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isFinite(n) || n < 0) return 0;
  return Math.floor(n);
}

function toRatio(raw: unknown): number {
  const n = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(1, n));
}

export function normalizeBrainWarmupStatus(raw: unknown): BrainWarmupStatus {
  const rec = raw && typeof raw === "object" && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {};
  const rawStatus = String(rec.status || "").trim().toLowerCase();
  const ready = Boolean(rec.ready) || rawStatus === "ready";
  const enabled = rec.enabled === undefined ? rawStatus !== "disabled" : Boolean(rec.enabled);
  const warming = !ready && (Boolean(rec.warming) || rawStatus === "warming");
  let status: BrainWarmupPhase = "idle";
  if (!enabled || rawStatus === "disabled") status = "disabled";
  else if (ready) status = "ready";
  else if (rawStatus === "error") status = "error";
  else if (warming) status = "warming";
  return {
    status,
    ready: status === "ready",
    warming: status === "warming",
    enabled: status !== "disabled",
    cached_count: toNonNegInt(rec.cached_count),
    max_entries: toNonNegInt(rec.max_entries),
    populated_count: toNonNegInt(rec.populated_count),
    total_intents: toNonNegInt(rec.total_intents),
    processed_intents: toNonNegInt(rec.processed_intents),
    duration_ms: toNonNegInt(rec.duration_ms),
    hit_rate: toRatio(rec.hit_rate),
    exact_hits: toNonNegInt(rec.exact_hits),
    semantic_hits: toNonNegInt(rec.semantic_hits),
    misses: toNonNegInt(rec.misses),
    last_error: typeof rec.last_error === "string" ? rec.last_error : "",
  };
}

export function getWarmupChipPresentation(
  state: BrainWarmupStatus | null,
  pollAttempts: number = 0,
  maxPollAttempts: number = WARMUP_MAX_POLL_ATTEMPTS
): WarmupChipPresentation {
  const canPoll = pollAttempts < maxPollAttempts;
  if (!state) {
    return {
      phase: "warming",
      label: "Warming memory...",
      title: "Checking semantic RAG cache warmup status",
      shouldPoll: canPoll,
      tone: "warming",
    };
  }
  if (state.status === "disabled" || !state.enabled) {
    return {
      phase: "disabled",
      label: "Memory cache off",
      title: "Semantic cache warmup is disabled",
      shouldPoll: false,
      tone: "muted",
    };
  }
  if (state.ready || state.status === "ready") {
    const pct = Math.round(state.hit_rate * 100);
    const cacheInfo = `${state.cached_count} cached`;
    const hitInfo = state.exact_hits + state.semantic_hits + state.misses > 0 ? ` • ${pct}% hit rate` : "";
    const durInfo = state.duration_ms > 0 ? ` • ${state.duration_ms}ms` : "";
    return {
      phase: "ready",
      label: "Memory ready",
      title: `Semantic cache ready (${cacheInfo}${hitInfo}${durInfo}). Click to re-warm.`,
      shouldPoll: false,
      tone: "ready",
    };
  }
  if (state.status === "error") {
    return {
      phase: "error",
      label: "Warmup paused",
      title: state.last_error ? `Warmup error: ${state.last_error}. Click to retry.` : "Warmup paused. Click to retry.",
      shouldPoll: false,
      tone: "error",
    };
  }
  const progress =
    state.total_intents > 0 ? ` (${state.processed_intents}/${state.total_intents})` : "";
  return {
    phase: state.status,
    label: "Warming memory...",
    title: `Prefetching semantic RAG context into cache${progress}`,
    shouldPoll: canPoll,
    tone: "warming",
  };
}
// --- PURE WARMUP STATUS HELPERS END ---

// --- PURE COMMAND PALETTE HELPERS START ---
export type CommandPaletteCategory =
  | "Navigation"
  | "Celestia"
  | "Steward"
  | "Cockpit"
  | "Recent Celestia Runs"
  | (string & {});

export type CommandPaletteIconKey =
  | "runs"
  | "memory"
  | "capabilities"
  | "celestia"
  | "throne"
  | "conclaves"
  | "ouroboros"
  | "steward"
  | "chat"
  | "search"
  | "camera"
  | "refresh"
  | "shield"
  | "sparkles"
  | "settings"
  | "activity";

export type CommandPaletteCapabilitiesTab =
  | "skills"
  | "mcp"
  | "automations"
  | "workflows"
  | "forge"
  | "apps";

export type CommandPaletteCelestiaTab =
  | "throne"
  | "conclaves"
  | "parliament"
  | "tot"
  | "foresight"
  | "evolver"
  | "arena"
  | "ouroboros";

export type CommandPaletteSettingsTab =
  | "general"
  | "providers"
  | "voice"
  | "companion"
  | "remote";

export type FuzzyHighlightSpan = readonly [number, number];

export interface CommandCenterPaletteItem {
  id: string;
  category: CommandPaletteCategory;
  label: string;
  description?: string;
  shortcut?: string;
  keywords?: readonly string[];
  iconKey?: CommandPaletteIconKey;
  priority?: number;
  onSelect: () => void;
}

export interface CommandCenterPaletteMatch {
  item: CommandCenterPaletteItem;
  score: number;
  labelSpans: FuzzyHighlightSpan[];
  matchedField: "all" | "label" | "keyword" | "description" | "category" | "multi";
}

export interface CommandCenterPaletteRegistry {
  register: (item: CommandCenterPaletteItem) => () => void;
  registerMany: (items: readonly CommandCenterPaletteItem[]) => () => void;
  unregister: (id: string) => boolean;
  has: (id: string) => boolean;
  get: (id: string) => CommandCenterPaletteItem | undefined;
  clear: () => void;
  list: () => CommandCenterPaletteItem[];
  filter: (query: string) => CommandCenterPaletteMatch[];
}

export interface CommandCenterPaletteRunSummary {
  runId: string;
  label: string;
  phase: string;
  statusDetail?: string;
}

export interface CommandCenterPaletteContext {
  stewardEnabled?: boolean;
  ragPanelCollapsed?: boolean;
  activeMissions?: number;
  pendingProposals?: number;
  recentCelestiaRuns?: readonly CommandCenterPaletteRunSummary[];
}

export interface CommandCenterPaletteHandlers {
  closePalette: () => void;
  openRuns: () => void;
  openMemoryJournal: () => void;
  openCapabilities: (tab?: CommandPaletteCapabilitiesTab) => void;
  openChat: () => void;
  openCelestia: (tab?: CommandPaletteCelestiaTab) => void;
  openShadeConclave: () => void;
  runStewardSweep: () => void;
  toggleStewardEnabled: () => void;
  createSnapshot: () => void;
  refreshCockpit: () => void;
  toggleRagTraces: () => void;
  toggleCouncilMode: () => void;
  openSettings: (tab?: CommandPaletteSettingsTab) => void;
  openGlobalPalette?: () => void;
}

export interface PaletteKeyboardEventLike {
  key: string;
  code?: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  shiftKey?: boolean;
}

export type PaletteKeyAction =
  | { type: "open" }
  | { type: "close" }
  | { type: "close_for_global" }
  | { type: "move"; delta: 1 | -1 }
  | { type: "first" }
  | { type: "last" }
  | { type: "select" };

const PALETTE_WORD_BOUNDARY_RE = /[\s/_\-.:&·()—–]/;

function isPaletteWordBoundary(lowerText: string, idx: number): boolean {
  return idx === 0 || PALETTE_WORD_BOUNDARY_RE.test(lowerText[idx - 1]);
}

export function mergePaletteHighlightSpans(
  spans: readonly FuzzyHighlightSpan[]
): FuzzyHighlightSpan[] {
  if (spans.length <= 1) return spans.map((s) => [s[0], s[1]] as const);
  const sorted = [...spans].sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const merged: Array<[number, number]> = [[sorted[0][0], sorted[0][1]]];
  for (let i = 1; i < sorted.length; i += 1) {
    const cur = merged[merged.length - 1];
    const next = sorted[i];
    if (next[0] <= cur[1]) {
      cur[1] = Math.max(cur[1], next[1]);
    } else {
      merged.push([next[0], next[1]]);
    }
  }
  return merged;
}

function canPaletteSubsequenceMatch(
  haystack: string,
  needle: string,
  hStart: number,
  nStart: number
): boolean {
  let hi = hStart;
  for (let ni = nStart; ni < needle.length; ni += 1) {
    const found = haystack.indexOf(needle[ni], hi);
    if (found < 0) return false;
    hi = found + 1;
  }
  return true;
}

function buildPaletteSubsequenceIndices(
  lower: string,
  token: string,
  preferBoundaries: boolean
): number[] | null {
  const indices: number[] = [];
  let pos = 0;
  for (let ti = 0; ti < token.length; ti += 1) {
    const ch = token[ti];
    const prev = indices.length > 0 ? indices[indices.length - 1] : -1;
    let chosen = -1;

    if (preferBoundaries) {
      let scan = pos;
      while (scan < lower.length) {
        const found = lower.indexOf(ch, scan);
        if (found < 0) break;
        if (found === prev + 1 || isPaletteWordBoundary(lower, found)) {
          if (canPaletteSubsequenceMatch(lower, token, found + 1, ti + 1)) {
            chosen = found;
            break;
          }
        }
        scan = found + 1;
      }
    }

    if (chosen < 0) {
      chosen = lower.indexOf(ch, pos);
      if (chosen < 0) return null;
    }

    indices.push(chosen);
    pos = chosen + 1;
  }
  return indices;
}

function scorePaletteSubsequence(
  lower: string,
  token: string,
  indices: readonly number[]
): number {
  let score = 55;
  let allBoundaries = true;
  for (let k = 0; k < indices.length; k += 1) {
    const idx = indices[k];
    const prev = k > 0 ? indices[k - 1] : -1;
    const boundary = isPaletteWordBoundary(lower, idx);
    if (!boundary) allBoundaries = false;

    if (k > 0 && idx === prev + 1) {
      score += 10;
    } else if (boundary) {
      score += 12;
    } else if (k > 0) {
      score -= Math.min(6, idx - prev - 1);
    }
  }
  if (token.length >= 2 && allBoundaries) {
    score += 18;
  }
  const spread = indices[indices.length - 1] - indices[0] + 1 - token.length;
  score -= Math.min(18, Math.floor(Math.max(0, spread) / 2));
  return Math.max(15, Math.min(105, score));
}

export function fuzzyScoreText(
  text: string,
  rawToken: string
): { score: number; spans: FuzzyHighlightSpan[] } | null {
  const token = rawToken.trim().toLowerCase();
  if (!token) return { score: 0, spans: [] };
  if (!text) return null;

  const lower = text.toLowerCase();
  const lenRatio = token.length / Math.max(1, text.length);

  if (lower === token) {
    return { score: 200, spans: [[0, text.length]] };
  }

  if (lower.startsWith(token)) {
    return { score: 165 + Math.round(lenRatio * 20), spans: [[0, token.length]] };
  }

  let searchFrom = 0;
  while (searchFrom < lower.length) {
    const idx = lower.indexOf(token, searchFrom);
    if (idx < 0) break;
    if (isPaletteWordBoundary(lower, idx)) {
      return {
        score: 140 - Math.min(20, idx) + Math.round(lenRatio * 12),
        spans: [[idx, idx + token.length]],
      };
    }
    searchFrom = idx + 1;
  }

  const subIdx = lower.indexOf(token);
  if (subIdx >= 0) {
    return {
      score: 110 - Math.min(20, subIdx) + Math.round(lenRatio * 10),
      spans: [[subIdx, subIdx + token.length]],
    };
  }

  const candBoundary = buildPaletteSubsequenceIndices(lower, token, true);
  const candEarliest = buildPaletteSubsequenceIndices(lower, token, false);
  if (!candBoundary && !candEarliest) return null;

  const scoreA = candBoundary ? scorePaletteSubsequence(lower, token, candBoundary) : -1;
  const scoreB = candEarliest ? scorePaletteSubsequence(lower, token, candEarliest) : -1;
  const bestIndices = scoreA >= scoreB ? candBoundary! : candEarliest!;
  const bestScore = Math.max(scoreA, scoreB);

  const rawSpans: FuzzyHighlightSpan[] = bestIndices.map((idx) => [idx, idx + 1] as const);
  return { score: bestScore, spans: mergePaletteHighlightSpans(rawSpans) };
}

function matchPaletteTokenAgainstItem(
  item: CommandCenterPaletteItem,
  token: string
): {
  score: number;
  labelSpans: FuzzyHighlightSpan[];
  field: "label" | "keyword" | "description" | "category";
} | null {
  const lowerToken = token.toLowerCase();
  const labelHit = fuzzyScoreText(item.label, lowerToken);
  let bestScore = labelHit ? labelHit.score : -1;
  let bestField: "label" | "keyword" | "description" | "category" = "label";

  if (item.keywords && item.keywords.length > 0) {
    let bestKw = -1;
    for (const kw of item.keywords) {
      if (!kw) continue;
      if (kw.toLowerCase() === lowerToken) {
        bestKw = Math.max(bestKw, 155);
      } else {
        const kwHit = fuzzyScoreText(kw, lowerToken);
        if (kwHit) bestKw = Math.max(bestKw, Math.round(kwHit.score * 0.85));
      }
    }
    if (bestKw >= 0) {
      const adjustedKw = labelHit ? bestKw + 10 : bestKw;
      if (adjustedKw > bestScore) {
        bestScore = adjustedKw;
        bestField = "keyword";
      }
    }
  }

  if (item.description) {
    const descHit = fuzzyScoreText(item.description, lowerToken);
    if (descHit) {
      const weighted = Math.round(descHit.score * 0.72);
      if (weighted > bestScore) {
        bestScore = weighted;
        bestField = "description";
      }
    }
  }

  const catHit = fuzzyScoreText(item.category, lowerToken);
  if (catHit) {
    const weighted = Math.round(catHit.score * 0.65);
    if (weighted > bestScore) {
      bestScore = weighted;
      bestField = "category";
    }
  }

  if (bestScore < 0) return null;
  return {
    score: bestScore,
    labelSpans: labelHit ? labelHit.spans : [],
    field: bestField,
  };
}

export function scoreCommandCenterPaletteItem(
  item: CommandCenterPaletteItem,
  rawQuery: string
): CommandCenterPaletteMatch | null {
  const q = rawQuery.trim();
  if (!q) {
    return { item, score: 0, labelSpans: [], matchedField: "all" };
  }

  const fullHit = matchPaletteTokenAgainstItem(item, q);
  const tokens = q.split(/\s+/).filter(Boolean);

  let multiHit: CommandCenterPaletteMatch | null = null;
  if (tokens.length > 1) {
    let totalScore = 0;
    let allInLabel = true;
    const collectedSpans: FuzzyHighlightSpan[] = [];
    let failed = false;

    for (const tok of tokens) {
      const hit = matchPaletteTokenAgainstItem(item, tok);
      if (!hit) {
        failed = true;
        break;
      }
      totalScore += hit.score;
      if (hit.labelSpans.length === 0) {
        allInLabel = false;
      } else {
        collectedSpans.push(...hit.labelSpans);
      }
    }

    if (!failed) {
      multiHit = {
        item,
        score: Math.round(totalScore / tokens.length) + (allInLabel ? 10 : 0),
        labelSpans: mergePaletteHighlightSpans(collectedSpans),
        matchedField: "multi",
      };
    }
  }

  if (!fullHit && !multiHit) return null;

  const fullMatch: CommandCenterPaletteMatch | null = fullHit
    ? {
        item,
        score: fullHit.score,
        labelSpans: fullHit.labelSpans,
        matchedField: fullHit.field,
      }
    : null;

  if (multiHit && (!fullMatch || multiHit.score >= fullMatch.score)) {
    return multiHit;
  }
  return fullMatch;
}

export function filterCommandCenterPaletteItems(
  items: readonly CommandCenterPaletteItem[],
  query: string
): CommandCenterPaletteMatch[] {
  if (!query.trim()) {
    return items.map((item) => ({
      item,
      score: 0,
      labelSpans: [],
      matchedField: "all" as const,
    }));
  }

  const ranked: Array<{ match: CommandCenterPaletteMatch; origIdx: number }> = [];
  for (let i = 0; i < items.length; i += 1) {
    const match = scoreCommandCenterPaletteItem(items[i], query);
    if (match) ranked.push({ match, origIdx: i });
  }

  ranked.sort(
    (a, b) =>
      b.match.score - a.match.score ||
      (b.match.item.priority ?? 0) - (a.match.item.priority ?? 0) ||
      a.origIdx - b.origIdx
  );
  return ranked.map((r) => r.match);
}

export function createCommandCenterPaletteRegistry(
  initialItems?: readonly CommandCenterPaletteItem[]
): CommandCenterPaletteRegistry {
  const store = new Map<string, CommandCenterPaletteItem>();

  const register = (item: CommandCenterPaletteItem): (() => void) => {
    store.set(item.id, item);
    return () => {
      if (store.get(item.id) === item) {
        store.delete(item.id);
      }
    };
  };

  const registerMany = (items: readonly CommandCenterPaletteItem[]): (() => void) => {
    const unsubs = items.map((item) => register(item));
    return () => {
      for (const unsub of unsubs) unsub();
    };
  };

  if (initialItems && initialItems.length > 0) {
    registerMany(initialItems);
  }

  const list = (): CommandCenterPaletteItem[] => Array.from(store.values());

  return {
    register,
    registerMany,
    unregister: (id: string) => store.delete(id),
    has: (id: string) => store.has(id),
    get: (id: string) => store.get(id),
    clear: () => store.clear(),
    list,
    filter: (query: string) => filterCommandCenterPaletteItems(list(), query),
  };
}

export function buildCommandCenterPaletteCommands(
  context: CommandCenterPaletteContext,
  handlers: CommandCenterPaletteHandlers
): CommandCenterPaletteItem[] {
  const close = handlers.closePalette;
  const activeMissions = Number(context.activeMissions ?? 0);
  const pendingProposals = Number(context.pendingProposals ?? 0);

  const list: CommandCenterPaletteItem[] = [
    // Navigation
    {
      id: "nav:runs",
      category: "Navigation",
      label: "Runs & Autonomous Missions",
      description:
        activeMissions > 0
          ? `${activeMissions} active mission${activeMissions === 1 ? "" : "s"} • teams & analytics`
          : "Missions, agent teams, plans & execution console",
      shortcut: "Ctrl+2",
      keywords: [
        "runs",
        "missions",
        "teams",
        "agents",
        "subagents",
        "workflows",
        "plans",
        "analytics",
        "execution",
      ],
      iconKey: "runs",
      priority: 10,
      onSelect: () => {
        close();
        handlers.openRuns();
      },
    },
    {
      id: "nav:memory",
      category: "Navigation",
      label: "Memory Journal & Context Vault",
      description: "Facts, activity ledger, knowledge graph & recall",
      shortcut: "Ctrl+4",
      keywords: ["memory", "journal", "facts", "graph", "rag", "recall", "fixes", "vault", "mj"],
      iconKey: "memory",
      priority: 10,
      onSelect: () => {
        close();
        handlers.openMemoryJournal();
      },
    },
    {
      id: "nav:capabilities",
      category: "Navigation",
      label: "Capabilities — Skills, MCP & Tools",
      description: "Skills, MCP servers, automations & workflows",
      shortcut: "Ctrl+3",
      keywords: [
        "capabilities",
        "skills",
        "mcp",
        "automations",
        "workflows",
        "tools",
        "forge",
        "apps",
      ],
      iconKey: "capabilities",
      priority: 10,
      onSelect: () => {
        close();
        handlers.openCapabilities();
      },
    },
    {
      id: "nav:forge",
      category: "Navigation",
      label: "Capabilities — Tool Forge",
      description: "Write, self-test & hot-load Python tools live",
      keywords: ["forge", "tools", "python", "capabilities", "hotload"],
      iconKey: "capabilities",
      priority: 8,
      onSelect: () => {
        close();
        handlers.openCapabilities("forge");
      },
    },
    {
      id: "nav:apps",
      category: "Navigation",
      label: "Capabilities — App Studio",
      description: "Launch persistent interactive Mini-Apps",
      keywords: ["apps", "studio", "mini-apps", "capabilities"],
      iconKey: "capabilities",
      priority: 8,
      onSelect: () => {
        close();
        handlers.openCapabilities("apps");
      },
    },
    {
      id: "nav:chat",
      category: "Navigation",
      label: "Chat Stage",
      description: "Return to conversation stream & live composer",
      shortcut: "Ctrl+1",
      keywords: ["chat", "conversation", "composer", "messages"],
      iconKey: "chat",
      priority: 8,
      onSelect: () => {
        close();
        handlers.openChat();
      },
    },

    // Celestia
    {
      id: "celestia:throne",
      category: "Celestia",
      label: "Celestia — Throne & Six Shades",
      description: "Sovereign decree theatre, edicts & Pantheon",
      shortcut: "Ctrl+5",
      keywords: [
        "celestia",
        "throne",
        "shades",
        "pantheon",
        "sovereign",
        "decree",
        "edicts",
        "logos",
        "asmoday",
        "istaroth",
        "naberius",
        "ronova",
        "gremory",
      ],
      iconKey: "throne",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("throne");
      },
    },
    {
      id: "celestia:conclaves",
      category: "Celestia",
      label: "Shade Conclave & Meeting Logs",
      description: "Inter-shade deliberations, verdicts & audience logs",
      keywords: ["shade", "conclave", "conclaves", "meetings", "audience", "council", "celestia", "sc"],
      iconKey: "conclaves",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openShadeConclave();
      },
    },
    {
      id: "celestia:parliament",
      category: "Celestia",
      label: "Celestia — Parliament & Petitions",
      description: "Bills, laws, petitions & faction vote heatmap",
      keywords: ["celestia", "parliament", "petitions", "bills", "laws", "votes"],
      iconKey: "celestia",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("parliament");
      },
    },
    {
      id: "celestia:tot",
      category: "Celestia",
      label: "Celestia — Tree of Thought",
      description: "Branching reasoning lab overseen by Logos",
      keywords: ["celestia", "tot", "tree", "thought", "reasoning", "logos"],
      iconKey: "celestia",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("tot");
      },
    },
    {
      id: "celestia:foresight",
      category: "Celestia",
      label: "Celestia — Neural Foresight",
      description: "Anticipated next actions & confidence signals",
      keywords: ["celestia", "foresight", "predictions", "anticipate", "istaroth"],
      iconKey: "celestia",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("foresight");
      },
    },
    {
      id: "celestia:evolver",
      category: "Celestia",
      label: "Celestia — Evolution Lab",
      description: "Prompt lineage, champions & rollback controls",
      keywords: ["celestia", "evolver", "evolution", "prompts", "naberius"],
      iconKey: "celestia",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("evolver");
      },
    },
    {
      id: "celestia:arena",
      category: "Celestia",
      label: "Celestia — Red/Blue Arena",
      description: "Adversarial verification duels & stress testing",
      keywords: ["celestia", "arena", "red", "blue", "duel", "ronova", "stress"],
      iconKey: "celestia",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("arena");
      },
    },
    {
      id: "celestia:ouroboros",
      category: "Celestia",
      label: "Celestia — Ouroboros Vitality",
      description: "Immune health, governor budget & Sentinel IQ",
      keywords: ["celestia", "ouroboros", "vitality", "immune", "heal", "sentinel", "governor"],
      iconKey: "ouroboros",
      priority: 9,
      onSelect: () => {
        close();
        handlers.openCelestia("ouroboros");
      },
    },

    // Steward
    {
      id: "steward:sweep",
      category: "Steward",
      label: "Steward — Run Subconscious Sweep",
      description:
        pendingProposals > 0
          ? `${pendingProposals} pending proposal${pendingProposals === 1 ? "" : "s"} awaiting review`
          : "Execute Key-2 hygiene, quarantine & health sweep",
      keywords: [
        "steward",
        "sweep",
        "key-2",
        "subconscious",
        "cleanup",
        "quarantine",
        "proposals",
        "stwd",
      ],
      iconKey: "steward",
      priority: 8,
      onSelect: () => {
        close();
        handlers.runStewardSweep();
      },
    },
    {
      id: "steward:toggle",
      category: "Steward",
      label: context.stewardEnabled
        ? "Steward — Pause Autonomous Steward"
        : "Steward — Enable Autonomous Steward",
      description: context.stewardEnabled ? "Currently active" : "Currently paused",
      keywords: ["steward", "pause", "enable", "toggle", "autonomous", "guard"],
      iconKey: "shield",
      priority: 8,
      onSelect: () => {
        close();
        handlers.toggleStewardEnabled();
      },
    },

    // Cockpit
    {
      id: "cockpit:snapshot",
      category: "Cockpit",
      label: "Snapshot Workspace Checkpoint",
      description: "Capture instant rollback checkpoint",
      keywords: ["snapshot", "checkpoint", "backup", "rollback", "save"],
      iconKey: "camera",
      priority: 6,
      onSelect: () => {
        close();
        handlers.createSnapshot();
      },
    },
    {
      id: "cockpit:refresh",
      category: "Cockpit",
      label: "Refresh Command Center Data",
      description: "Reload KPIs, Steward, Shades & activity snapshot",
      keywords: ["refresh", "reload", "sync", "overview", "cockpit"],
      iconKey: "refresh",
      priority: 6,
      onSelect: () => {
        close();
        handlers.refreshCockpit();
      },
    },
    {
      id: "cockpit:rag",
      category: "Cockpit",
      label: context.ragPanelCollapsed
        ? "Expand Live Self-RAG Trace Panel"
        : "Collapse Live Self-RAG Trace Panel",
      description: "Toggle live retrieval stages & citations drawer",
      keywords: ["rag", "self-rag", "traces", "citations", "panel", "toggle"],
      iconKey: "search",
      priority: 6,
      onSelect: () => {
        close();
        handlers.toggleRagTraces();
      },
    },
    {
      id: "cockpit:council",
      category: "Cockpit",
      label: "Launch Multi-Model Council Mode",
      description: "3-seat parallel deliberation in Chat",
      keywords: ["council", "deliberation", "3-seat", "chat"],
      iconKey: "sparkles",
      priority: 6,
      onSelect: () => {
        close();
        handlers.toggleCouncilMode();
      },
    },
    {
      id: "cockpit:remote",
      category: "Cockpit",
      label: "Phone & Remote Bridge Settings",
      description: "Mobile PWA QR pairing, Telegram & Discord alerts",
      keywords: ["phone", "remote", "bridge", "qr", "telegram", "discord", "settings"],
      iconKey: "settings",
      priority: 6,
      onSelect: () => {
        close();
        handlers.openSettings("remote");
      },
    },
  ];

  if (handlers.openGlobalPalette) {
    const openGlobal = handlers.openGlobalPalette;
    list.push({
      id: "cockpit:global-palette",
      category: "Cockpit",
      label: "Open Global Workbench Palette",
      description: "Search threads, models, themes & global commands",
      shortcut: "Ctrl+Shift+K",
      keywords: ["global", "palette", "threads", "models", "themes"],
      iconKey: "search",
      priority: 3,
      onSelect: () => {
        close();
        openGlobal();
      },
    });
  }

  for (const run of (context.recentCelestiaRuns || []).slice(0, 5)) {
    list.push({
      id: `celestia-run:${run.runId}`,
      category: "Recent Celestia Runs",
      label: `${run.label} (${run.phase})`,
      description: run.statusDetail,
      keywords: ["celestia", "run", "operation", run.phase, run.label].filter(Boolean),
      iconKey: "activity",
      priority: 4,
      onSelect: () => {
        close();
        handlers.openCelestia("throne");
      },
    });
  }

  return list;
}

export function resolveCommandPaletteKeyAction(
  ev: PaletteKeyboardEventLike,
  isOpen: boolean
): PaletteKeyAction | null {
  const mod = Boolean(ev.ctrlKey || ev.metaKey);
  const k = String(ev.key || "").toLowerCase();
  const isK = ev.code === "KeyK" || k === "k";

  if (mod && !ev.altKey && !ev.shiftKey && isK) {
    return isOpen ? { type: "close" } : { type: "open" };
  }
  if (mod && !ev.altKey && ev.shiftKey && isK) {
    return isOpen ? { type: "close_for_global" } : null;
  }
  if (!isOpen) return null;

  if (ev.key === "Escape") return { type: "close" };
  if (ev.key === "ArrowDown") return { type: "move", delta: 1 };
  if (ev.key === "ArrowUp") return { type: "move", delta: -1 };
  if (ev.key === "Home") return { type: "first" };
  if (ev.key === "End") return { type: "last" };
  if (ev.key === "Enter") return { type: "select" };
  return null;
}

export function stepCommandPaletteIndex(
  currentIdx: number,
  count: number,
  delta: 1 | -1
): number {
  if (count <= 0) return 0;
  return (((currentIdx + delta) % count) + count) % count;
}

export function dispatchCommandPaletteSelection(
  matches: readonly CommandCenterPaletteMatch[],
  activeIdx: number
): CommandCenterPaletteItem | null {
  if (matches.length === 0) return null;
  if (!Number.isInteger(activeIdx) || activeIdx < 0 || activeIdx >= matches.length) {
    return null;
  }
  const item = matches[activeIdx].item;
  item.onSelect();
  return item;
}
// --- PURE COMMAND PALETTE HELPERS END ---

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

const PALETTE_ICON_MAP: Record<CommandPaletteIconKey, typeof Search> = {
  runs: Cpu,
  memory: Database,
  capabilities: Workflow,
  celestia: Crown,
  throne: Crown,
  conclaves: Users,
  ouroboros: InfinityIcon,
  steward: Shield,
  chat: MessageSquare,
  search: Search,
  camera: Camera,
  refresh: RefreshCw,
  shield: Shield,
  sparkles: Sparkles,
  settings: Smartphone,
  activity: Activity,
};

function renderPaletteHighlightedLabel(
  label: string,
  spans: readonly FuzzyHighlightSpan[]
): ReactNode {
  if (!spans || spans.length === 0) return label;
  const parts: ReactNode[] = [];
  let cursor = 0;
  for (let i = 0; i < spans.length; i += 1) {
    const start = Math.max(cursor, Math.min(label.length, spans[i][0]));
    const end = Math.max(start, Math.min(label.length, spans[i][1]));
    if (start > cursor) {
      parts.push(label.slice(cursor, start));
    }
    if (end > start) {
      parts.push(
        <mark
          key={`${start}-${end}`}
          className="rounded-[2px] px-[1px] bg-[var(--accent-soft)] text-[var(--accent)] font-semibold"
        >
          {label.slice(start, end)}
        </mark>
      );
    }
    cursor = end;
  }
  if (cursor < label.length) {
    parts.push(label.slice(cursor));
  }
  return parts;
}

interface CommandCenterPaletteModalProps {
  open: boolean;
  onClose: () => void;
  registry: CommandCenterPaletteRegistry;
}

function CommandCenterPaletteModal({
  open,
  onClose,
  registry,
}: CommandCenterPaletteModalProps) {
  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const optionRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIdx(0);
    const timer = window.setTimeout(() => inputRef.current?.focus(), 0);
    return () => window.clearTimeout(timer);
  }, [open]);

  const matches = useMemo(() => registry.filter(query), [registry, query]);
  const isSearching = query.trim().length > 0;

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  useEffect(() => {
    if (matches.length === 0) {
      if (activeIdx !== 0) setActiveIdx(0);
    } else if (activeIdx >= matches.length) {
      setActiveIdx(matches.length - 1);
    }
  }, [activeIdx, matches.length]);

  const activeMatch = matches[activeIdx];

  useEffect(() => {
    if (!open || !activeMatch) return;
    const el = optionRefs.current.get(activeMatch.item.id);
    el?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeMatch]);

  if (!open) return null;

  const grouped = new Map<string, Array<{ entry: CommandCenterPaletteMatch; idx: number }>>();
  if (!isSearching) {
    matches.forEach((entry, idx) => {
      const arr = grouped.get(entry.item.category) || [];
      arr.push({ entry, idx });
      grouped.set(entry.item.category, arr);
    });
  }

  const renderOption = (
    entry: CommandCenterPaletteMatch,
    idx: number,
    showCategoryBadge: boolean
  ) => {
    const { item, labelSpans } = entry;
    const Icon = item.iconKey ? PALETTE_ICON_MAP[item.iconKey] : Orbit;
    const active = idx === activeIdx;
    return (
      <button
        key={item.id}
        id={`cc-pal-opt-${item.id}`}
        ref={(el) => {
          if (el) optionRefs.current.set(item.id, el);
          else optionRefs.current.delete(item.id);
        }}
        type="button"
        role="option"
        aria-selected={active}
        onMouseEnter={() => setActiveIdx(idx)}
        onClick={item.onSelect}
        className={`w-full px-3 py-2 rounded-xl flex items-center justify-between gap-3 text-left text-xs transition ${
          active
            ? "bg-[var(--accent-soft)] text-[var(--text-primary)]"
            : "text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
        }`}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <Icon
            className={`w-3.5 h-3.5 shrink-0 ${
              active ? "text-[var(--accent)]" : "text-[var(--text-muted)]"
            }`}
          />
          <div className="min-w-0">
            <div className="truncate font-medium">
              {renderPaletteHighlightedLabel(item.label, labelSpans)}
            </div>
            {item.description && (
              <div className="truncate text-[10.5px] text-[var(--text-muted)]">
                {item.description}
              </div>
            )}
          </div>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {showCategoryBadge && (
            <span className="px-1.5 py-0.5 rounded-md bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[9.5px] font-mono uppercase tracking-wider text-[var(--text-muted)]">
              {item.category}
            </span>
          )}
          {item.shortcut && (
            <kbd className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-muted)]">
              {item.shortcut}
            </kbd>
          )}
        </div>
      </button>
    );
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/60 backdrop-blur-[2px] flex items-start justify-center pt-[11vh] px-4"
      role="dialog"
      aria-modal="true"
      aria-label="Command Center Command Palette"
      onClick={onClose}
    >
      <div
        className="w-full max-w-xl rounded-2xl glass-modal overflow-hidden flex flex-col max-h-[70vh]"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-[var(--border-subtle)] flex items-center gap-2.5">
          <Search className="w-4 h-4 text-[var(--accent)] shrink-0" />
          <input
            ref={inputRef}
            role="combobox"
            aria-expanded={open}
            aria-controls="cc-command-palette-list"
            aria-autocomplete="list"
            aria-activedescendant={activeMatch ? `cc-pal-opt-${activeMatch.item.id}` : undefined}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              const action = resolveCommandPaletteKeyAction(e, true);
              if (!action) return;
              if (action.type === "close") {
                e.preventDefault();
                e.stopPropagation();
                onClose();
              } else if (action.type === "move") {
                e.preventDefault();
                setActiveIdx((i) => stepCommandPaletteIndex(i, matches.length, action.delta));
              } else if (action.type === "first") {
                e.preventDefault();
                setActiveIdx(0);
              } else if (action.type === "last") {
                e.preventDefault();
                setActiveIdx(Math.max(0, matches.length - 1));
              } else if (action.type === "select") {
                e.preventDefault();
                dispatchCommandPaletteSelection(matches, activeIdx);
              }
            }}
            placeholder="Jump to Runs, Memory Journal, Capabilities, Celestia, Steward, Shade Conclave..."
            className="flex-1 bg-transparent text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] outline-none"
          />
          <kbd className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[var(--text-muted)]">
            Esc
          </kbd>
        </div>

        <div
          id="cc-command-palette-list"
          role="listbox"
          aria-label="Command Center commands"
          className="flex-1 overflow-y-auto p-2 space-y-2"
        >
          {matches.length === 0 ? (
            <div className="py-8 text-center text-xs text-[var(--text-muted)]">
              No matching Command Center targets.
            </div>
          ) : isSearching ? (
            <div className="space-y-0.5">
              {matches.map((entry, idx) => renderOption(entry, idx, true))}
            </div>
          ) : (
            Array.from(grouped.entries()).map(([categoryName, entries]) => (
              <div key={categoryName} className="space-y-0.5">
                <div className="px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                  {categoryName}
                </div>
                {entries.map(({ entry, idx }) => renderOption(entry, idx, false))}
              </div>
            ))
          )}
        </div>

        <div className="px-4 py-2 border-t border-[var(--border-subtle)] bg-[var(--bg-panel)] flex items-center justify-between gap-2 text-[10px] font-mono text-[var(--text-muted)] select-none shrink-0">
          <span>↑↓ Navigate · ↵ Jump · Esc Close</span>
          <span>Ctrl+K Toggle · Ctrl+Shift+K Global</span>
        </div>
      </div>
    </div>
  );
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
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const setCommandPaletteOpen = useWorkbenchStore((s) => s.setCommandPaletteOpen);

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
  const [warmupStatus, setWarmupStatus] = useState<BrainWarmupStatus | null>(null);
  const [warmupPollTick, setWarmupPollTick] = useState(0);
  const warmupAutoTriggeredRef = useRef(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const paletteActionsRef = useRef({
    load: () => {},
    runStewardSweep: () => {},
    toggleStewardEnabled: () => {},
    createQuickSnapshot: () => {},
  });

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

  const fetchWarmupStatus = useCallback(async (): Promise<BrainWarmupStatus | null> => {
    try {
      const res = await fetch("/api/brain/warmup-status");
      if (!res.ok) return null;
      const next = normalizeBrainWarmupStatus(await res.json());
      setWarmupStatus(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  const triggerManualWarmup = useCallback(async () => {
    setWarmupStatus((prev) =>
      prev ? { ...prev, status: "warming", ready: false, warming: true } : null
    );
    try {
      await fetch("/api/brain/warmup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force: true }),
      });
    } catch {
      // ignore transient errors; polling will reflect server state
    } finally {
      setWarmupPollTick((t) => t + 1);
    }
  }, []);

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
        fetchWarmupStatus(),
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
    let cancelled = false;
    let timerId: number | null = null;
    let attempts = 0;

    const pollOnce = async () => {
      const snap = await fetchWarmupStatus();
      if (cancelled) return;
      if (
        attempts === 0 &&
        snap &&
        snap.status === "idle" &&
        snap.enabled &&
        !snap.ready &&
        !snap.warming &&
        !warmupAutoTriggeredRef.current
      ) {
        warmupAutoTriggeredRef.current = true;
        void fetch("/api/brain/warmup", { method: "POST" }).catch(() => {});
      }
      const pres = getWarmupChipPresentation(snap, attempts, WARMUP_MAX_POLL_ATTEMPTS);
      if (pres.shouldPoll) {
        attempts += 1;
        timerId = window.setTimeout(() => {
          void pollOnce();
        }, WARMUP_POLL_INTERVAL_MS);
      }
    };

    void pollOnce();
    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [fetchWarmupStatus, warmupPollTick]);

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

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const action = resolveCommandPaletteKeyAction(e, paletteOpen);
      if (!action) return;
      if (action.type === "open") {
        e.preventDefault();
        e.stopPropagation();
        if (useWorkbenchStore.getState().commandPaletteOpen) {
          setCommandPaletteOpen(false);
        }
        setPaletteOpen(true);
      } else if (action.type === "close") {
        e.preventDefault();
        e.stopPropagation();
        setPaletteOpen(false);
      } else if (action.type === "close_for_global") {
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [paletteOpen, setCommandPaletteOpen]);

  const stewardEnabled = Boolean(steward?.enabled);
  const pendingProposalCount = steward?.pending_proposals?.length ?? 0;

  paletteActionsRef.current = {
    load: () => void load(),
    runStewardSweep: () => void runStewardSweep(),
    toggleStewardEnabled: () => void toggleStewardFlag("enabled"),
    createQuickSnapshot: () => void createQuickSnapshot(),
  };

  const paletteRegistry = useMemo(() => {
    const recentCelestiaRuns = (celestiaRunOrder || [])
      .slice(0, 5)
      .map((rid) => celestiaRuns?.[rid])
      .filter((r): r is NonNullable<typeof r> => Boolean(r))
      .map((r) => ({
        runId: r.runId,
        label: r.label,
        phase: r.phase,
        statusDetail: r.statusDetail,
      }));

    const commands = buildCommandCenterPaletteCommands(
      {
        stewardEnabled,
        ragPanelCollapsed,
        activeMissions,
        pendingProposals: pendingProposalCount,
        recentCelestiaRuns,
      },
      {
        closePalette: () => setPaletteOpen(false),
        openRuns: () => setNav("runs"),
        openMemoryJournal: () => setNav("memory"),
        openCapabilities: (tab) => {
          if (tab) setCapabilitiesTab(tab);
          setNav("capabilities");
        },
        openChat: () => setNav("chat"),
        openCelestia: (tab) => {
          if (tab) {
            if (openCelestiaTab) openCelestiaTab(tab);
            else {
              setCelestiaTab(tab);
              setNav("celestia");
            }
          } else {
            setNav("celestia");
          }
        },
        openShadeConclave: () => {
          if (openCelestiaTab) openCelestiaTab("conclaves");
          else {
            setCelestiaTab("conclaves");
            setNav("celestia");
          }
        },
        runStewardSweep: () => paletteActionsRef.current.runStewardSweep(),
        toggleStewardEnabled: () => paletteActionsRef.current.toggleStewardEnabled(),
        createSnapshot: () => paletteActionsRef.current.createQuickSnapshot(),
        refreshCockpit: () => paletteActionsRef.current.load(),
        toggleRagTraces: () => setRagPanelCollapsed((c) => !c),
        toggleCouncilMode: () => {
          setCouncilMode(true);
          setNav("chat");
        },
        openSettings: (tab) => openSettingsModal(tab ?? "general"),
        openGlobalPalette: () => setCommandPaletteOpen(true),
      }
    );

    return createCommandCenterPaletteRegistry(commands);
  }, [
    activeMissions,
    celestiaRunOrder,
    celestiaRuns,
    openCelestiaTab,
    openSettingsModal,
    pendingProposalCount,
    ragPanelCollapsed,
    setCapabilitiesTab,
    setCelestiaTab,
    setCommandPaletteOpen,
    setCouncilMode,
    setNav,
    stewardEnabled,
  ]);

  const warmupChip = getWarmupChipPresentation(warmupStatus);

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
          <button
            type="button"
            data-testid="brain-warmup-status-chip"
            aria-live="polite"
            title={warmupChip.title}
            onClick={() => {
              if (warmupChip.phase === "ready" || warmupChip.phase === "error") {
                void triggerManualWarmup();
              }
            }}
            className={`px-2 py-0.5 rounded-full text-[10px] font-mono border inline-flex items-center gap-1.5 transition ${
              warmupChip.tone === "ready"
                ? "bg-emerald-500/15 text-emerald-300 border-emerald-400/30 hover:bg-emerald-500/20 cursor-pointer"
                : warmupChip.tone === "error"
                ? "bg-[var(--danger)]/15 text-[var(--danger)] border-[var(--danger)]/30 hover:bg-[var(--danger)]/20 cursor-pointer"
                : warmupChip.tone === "muted"
                ? "bg-[var(--bg-panel)] text-[var(--text-muted)] border-[var(--border-subtle)] cursor-default"
                : "bg-amber-500/15 text-amber-300 border-amber-400/30 cursor-default"
            }`}
          >
            {warmupChip.tone === "warming" ? (
              <Loader2 className="w-3 h-3 animate-spin" />
            ) : warmupChip.tone === "ready" ? (
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-400" />
            ) : (
              <Database className="w-3 h-3" />
            )}
            <span>{warmupChip.label}</span>
            {warmupChip.tone === "ready" && warmupStatus && warmupStatus.cached_count > 0 && (
              <span className="opacity-80">· {warmupStatus.cached_count}</span>
            )}
          </button>
        </div>
        <div className="flex items-center gap-2">
          {toast && (
            <span className="px-2.5 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] text-[11px] font-medium">
              {toast}
            </span>
          )}
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            aria-keyshortcuts="Control+K Meta+K"
            className="h-7 px-2.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] hover:border-[var(--accent)]/50 hover:bg-[var(--bg-hover)] text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1.5 transition"
          >
            <Search className="w-3.5 h-3.5 text-[var(--accent)]" />
            <span>Command Palette</span>
            <kbd className="px-1 py-0 rounded bg-[var(--bg-base)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-muted)]">
              Ctrl+K
            </kbd>
          </button>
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

      <CommandCenterPaletteModal
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        registry={paletteRegistry}
      />
    </div>
  );
}
