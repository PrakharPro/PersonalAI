import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  Calendar,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  Cpu,
  Database,
  FileCode2,
  FolderPlus,
  History,
  Loader2,
  MessageSquare,
  Pencil,
  Pin,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
  Trash2,
  Wrench,
  X,
} from "lucide-react";
import { api } from "../api";
import { KnowledgeGraphView } from "../components/KnowledgeGraphView";
import { RecallTimelineView } from "../components/RecallTimelineView";
import { useWorkbenchStore } from "../store";
import type { KnowledgeFolder, KnowledgeSearchHit, KnowledgeStatus, MemoryRecordItem, OpenLoopItem } from "../types";

// --- PURE REPLAY HELPERS START ---
export interface ReplayMemorySummary {
  id: number;
  category?: string;
  content: string;
  importance?: number;
  pinned?: boolean | number;
  provenance?: string;
  created_at?: string | number;
  iso_ts?: string;
  date_key?: string;
  scope?: string;
}

export interface ReplayTurn {
  id?: number | string | null;
  thread_id?: string;
  role: string;
  content: string;
  created_at?: string | number;
  iso_ts?: string;
  ts?: number;
  provider?: string;
  model?: string;
  pose?: string | null;
  mood?: string | null;
  subvocal?: string;
  thinking?: string;
  source?: string;
  tool_traces?: Array<Record<string, unknown>>;
  attachments?: Array<Record<string, unknown>>;
  is_anchor?: boolean;
}

export interface ReplayChunk {
  file_path: string;
  symbol?: string;
  start_line?: number;
  end_line?: number;
  content: string;
  score?: number | null;
  source?: string;
}

export interface ReplayToolCall {
  turn_index?: number;
  turn_id?: number | string | null;
  turn_role?: string;
  created_at?: string;
  trace_id?: string;
  tool_name: string;
  status?: string;
  args_preview?: string;
  summary?: string;
  output_preview?: string;
  duration_ms?: number;
}

export interface ReplayReasoningStep {
  step: number;
  kind: string;
  label: string;
  detail: string;
  ts?: string;
  turn_index?: number;
}

export interface ReplayRelatedMemory {
  id: number;
  category: string;
  content: string;
  created_at?: string | number;
  iso_ts?: string;
  date_key?: string;
}

export interface MemoryReplayPayload {
  ok?: boolean;
  memory: ReplayMemorySummary;
  thread: { id: string; title: string; workspace_path?: string } | null;
  turns: ReplayTurn[];
  retrieved_chunks: ReplayChunk[];
  tool_calls: ReplayToolCall[];
  reasoning_trace: ReplayReasoningStep[];
  activity_events?: Array<Record<string, unknown>>;
  related_memories: ReplayRelatedMemory[];
  stats: {
    turn_count: number;
    chunk_count: number;
    tool_call_count: number;
    reasoning_step_count: number;
  };
}

export interface DateTimelineChip {
  key: string;
  label: string;
  count: number;
}

export type ReplayDrawerTab = "conversation" | "chunks" | "tools" | "reasoning";

export interface ReplayDrawerState {
  open: boolean;
  memory: ReplayMemorySummary | null;
  loading: boolean;
  error: string | null;
  data: MemoryReplayPayload | null;
  activeTab: ReplayDrawerTab;
}

export type ReplayDrawerAction =
  | { type: "OPEN"; memory: ReplayMemorySummary }
  | { type: "LOAD_SUCCESS"; data: MemoryReplayPayload }
  | { type: "LOAD_ERROR"; error: string }
  | { type: "CLOSE" }
  | { type: "SET_TAB"; tab: ReplayDrawerTab };

const UTC_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DATE_KEY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 86_400_000;

export function toMemoryEpochMs(raw: string | number | undefined): number | null {
  if (raw === undefined || raw === null) return null;
  if (typeof raw === "number") {
    if (!Number.isFinite(raw) || raw <= 0) return null;
    return raw >= 1e12 ? raw : raw * 1000;
  }
  const text = String(raw).trim();
  if (!text) return null;
  const numeric = Number(text);
  if (Number.isFinite(numeric) && numeric > 0) {
    return numeric >= 1e12 ? numeric : numeric * 1000;
  }
  const parsed = Date.parse(text);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

export function toMemoryDateKey(raw: string | number | undefined): string {
  const ms = toMemoryEpochMs(raw);
  if (ms === null) return "";
  return new Date(ms).toISOString().slice(0, 10);
}

export function formatShortDateLabel(dateKey: string): string {
  const match = DATE_KEY_RE.exec(String(dateKey || "").trim());
  if (!match) return dateKey;
  const monthIdx = Number(match[2]) - 1;
  const day = Number(match[3]);
  const monthName = UTC_MONTHS[monthIdx];
  return monthName ? `${monthName} ${day}` : dateKey;
}

export function formatMemoryTimestamp(raw: string | number | undefined): string {
  const ms = toMemoryEpochMs(raw);
  if (ms === null) return "";
  const iso = new Date(ms).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)}`;
}

export function collectMemoryDateChips(
  memories: ReadonlyArray<{ created_at?: string | number }>
): DateTimelineChip[] {
  const counts = new Map<string, number>();
  for (const m of memories) {
    const key = toMemoryDateKey(m.created_at);
    if (!key) continue;
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return Array.from(counts.entries())
    .sort((a, b) => b[0].localeCompare(a[0]))
    .map(([key, count]) => ({
      key,
      label: formatShortDateLabel(key),
      count,
    }));
}

export function filterMemoriesByDate<T extends { created_at?: string | number }>(
  memories: ReadonlyArray<T>,
  dateFilter: string,
  nowMs: number = Date.now()
): T[] {
  const mode = String(dateFilter || "all").trim();
  if (!mode || mode === "all") return memories.slice();
  if (mode === "today") {
    const todayKey = new Date(nowMs).toISOString().slice(0, 10);
    return memories.filter((m) => toMemoryDateKey(m.created_at) === todayKey);
  }
  if (mode === "7d") {
    const cutoff = nowMs - 7 * DAY_MS;
    return memories.filter((m) => {
      const ms = toMemoryEpochMs(m.created_at);
      return ms !== null && ms >= cutoff;
    });
  }
  if (mode === "30d") {
    const cutoff = nowMs - 30 * DAY_MS;
    return memories.filter((m) => {
      const ms = toMemoryEpochMs(m.created_at);
      return ms !== null && ms >= cutoff;
    });
  }
  return memories.filter((m) => toMemoryDateKey(m.created_at) === mode);
}

export const INITIAL_REPLAY_DRAWER_STATE: ReplayDrawerState = {
  open: false,
  memory: null,
  loading: false,
  error: null,
  data: null,
  activeTab: "conversation",
};

export function replayDrawerReducer(
  state: ReplayDrawerState,
  action: ReplayDrawerAction
): ReplayDrawerState {
  switch (action.type) {
    case "OPEN":
      return {
        open: true,
        memory: action.memory,
        loading: true,
        error: null,
        data: null,
        activeTab: "conversation",
      };
    case "LOAD_SUCCESS":
      return {
        ...state,
        loading: false,
        error: null,
        data: action.data,
        memory: action.data.memory ?? state.memory,
      };
    case "LOAD_ERROR":
      return {
        ...state,
        loading: false,
        error: action.error,
        data: null,
      };
    case "CLOSE":
      return {
        ...INITIAL_REPLAY_DRAWER_STATE,
      };
    case "SET_TAB":
      return {
        ...state,
        activeTab: action.tab,
      };
    default:
      return state;
  }
}
// --- PURE REPLAY HELPERS END ---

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

export interface JumpedMemoryFallback {
  id: number;
  category: string;
  content: string;
}

export interface MemoryJumpSelectionResult<T> {
  matched: T | null;
  fallbackMemory: JumpedMemoryFallback | null;
  shouldResetFilters: boolean;
  scrollKey: string | null;
}

export function parsePositiveJumpId(raw: unknown): number | null {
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

export function normalizeMemoryJumpTab(raw: unknown): MemoryJournalJumpTab {
  const val = String(raw || "").trim().toLowerCase();
  if (val === "activity") return "activity";
  if (val === "graph") return "graph";
  return "facts";
}

export function parseMemoryJournalJumpPayload(raw: unknown): MemoryJournalJumpPayload | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const entryId = parsePositiveJumpId(obj.entryId ?? obj.memoryId ?? obj.memory_id ?? obj.entry_id);
  const activityId = parsePositiveJumpId(obj.activityId ?? obj.activity_id);
  const tab = normalizeMemoryJumpTab(obj.tab ?? obj.memory_tab);
  const query = typeof obj.query === "string" && obj.query.trim() ? obj.query.trim() : undefined;
  const category = typeof obj.category === "string" && obj.category.trim() ? obj.category.trim() : undefined;
  const snippet = typeof obj.snippet === "string" && obj.snippet.trim() ? obj.snippet.trim() : undefined;
  const source = typeof obj.source === "string" && obj.source.trim() ? obj.source.trim() : "unknown";
  const rawTs = Number(obj.ts);
  const ts = Number.isFinite(rawTs) && rawTs > 0 ? rawTs : Date.now();
  if (entryId === null && activityId === null && !query && tab === "facts") {
    return null;
  }
  return {
    entryId,
    activityId: activityId ?? undefined,
    tab,
    query,
    category,
    snippet,
    source,
    ts,
  };
}

export function readPendingMemoryJournalJump(
  search: string,
  historyState: unknown,
  storageRaw?: string | null
): MemoryJournalJumpPayload | null {
  let stateCandidate: MemoryJournalJumpPayload | null = null;
  if (historyState && typeof historyState === "object" && !Array.isArray(historyState)) {
    const hs = historyState as Record<string, unknown>;
    if (MEMORY_JOURNAL_JUMP_STATE_KEY in hs) {
      stateCandidate = parseMemoryJournalJumpPayload(hs[MEMORY_JOURNAL_JUMP_STATE_KEY]);
    } else if ("entryId" in hs || "memory_id" in hs) {
      stateCandidate = parseMemoryJournalJumpPayload(hs);
    }
  }

  const params = new URLSearchParams(search || "");
  const urlEntryId = parsePositiveJumpId(params.get("memory_id") ?? params.get("entry_id"));
  const urlActivityId = parsePositiveJumpId(params.get("activity_id"));
  const rawUrlTab = params.get("memory_tab") ?? params.get("tab");
  const urlQuery = String(params.get("memory_query") || "").trim() || undefined;

  if (urlEntryId !== null || urlActivityId !== null || rawUrlTab || urlQuery) {
    const tab: MemoryJournalJumpTab = rawUrlTab
      ? normalizeMemoryJumpTab(rawUrlTab)
      : urlEntryId !== null
        ? "facts"
        : urlActivityId !== null
          ? "activity"
          : "facts";
    const matchesState =
      stateCandidate !== null &&
      ((urlEntryId !== null && stateCandidate.entryId === urlEntryId) ||
        (urlActivityId !== null && stateCandidate.activityId === urlActivityId) ||
        (urlEntryId === null && urlActivityId === null && stateCandidate.tab === tab));
    return parseMemoryJournalJumpPayload({
      entryId: urlEntryId,
      activityId: urlActivityId,
      tab,
      query: urlQuery ?? (matchesState ? stateCandidate?.query : undefined),
      category: matchesState ? stateCandidate?.category : undefined,
      snippet: matchesState ? stateCandidate?.snippet : undefined,
      source: matchesState ? stateCandidate?.source : "url",
      ts: matchesState ? stateCandidate?.ts : Date.now(),
    });
  }

  if (stateCandidate !== null) return stateCandidate;

  if (typeof storageRaw === "string" && storageRaw.trim()) {
    try {
      const parsed: unknown = JSON.parse(storageRaw);
      return parseMemoryJournalJumpPayload(parsed);
    } catch {
      return null;
    }
  }

  return null;
}

export function stripMemoryJournalJumpParams(currentHref: string): string {
  const url = new URL(currentHref || "/", "http://127.0.0.1");
  url.searchParams.delete("memory_id");
  url.searchParams.delete("entry_id");
  url.searchParams.delete("activity_id");
  url.searchParams.delete("memory_tab");
  url.searchParams.delete("memory_query");
  return `${url.pathname}${url.search}${url.hash}`;
}

export function stripMemoryJournalJumpHistoryState(currentState: unknown): unknown {
  if (!currentState || typeof currentState !== "object" || Array.isArray(currentState)) {
    return currentState;
  }
  const obj = currentState as Record<string, unknown>;
  if (!(MEMORY_JOURNAL_JUMP_STATE_KEY in obj)) {
    return currentState;
  }
  const next: Record<string, unknown> = { ...obj };
  delete next[MEMORY_JOURNAL_JUMP_STATE_KEY];
  return Object.keys(next).length > 0 ? next : null;
}

export function selectJumpedMemoryEntry<T extends { id: number; category?: string; content: string }>(
  memories: ReadonlyArray<T>,
  jump: MemoryJournalJumpPayload
): MemoryJumpSelectionResult<T> {
  if (jump.tab === "facts") {
    if (jump.entryId !== null) {
      const matched = memories.find((m) => Number(m.id) === jump.entryId) ?? null;
      if (matched) {
        return {
          matched,
          fallbackMemory: null,
          shouldResetFilters: true,
          scrollKey: "memory:" + String(matched.id),
        };
      }
      return {
        matched: null,
        fallbackMemory: {
          id: jump.entryId,
          category: jump.category || "facts",
          content: jump.snippet || "Memory #" + String(jump.entryId),
        },
        shouldResetFilters: true,
        scrollKey: null,
      };
    }
    if (jump.query) {
      const needle = jump.query.trim().toLowerCase();
      const matched = needle
        ? memories.find((m) => String(m.content || "").toLowerCase().includes(needle)) ?? null
        : null;
      return {
        matched,
        fallbackMemory: null,
        shouldResetFilters: true,
        scrollKey: matched ? "memory:" + String(matched.id) : null,
      };
    }
    return { matched: null, fallbackMemory: null, shouldResetFilters: false, scrollKey: null };
  }
  if (jump.tab === "activity") {
    return {
      matched: null,
      fallbackMemory: null,
      shouldResetFilters: false,
      scrollKey:
        jump.activityId !== undefined && jump.activityId !== null
          ? "activity:" + String(jump.activityId)
          : null,
    };
  }
  return { matched: null, fallbackMemory: null, shouldResetFilters: false, scrollKey: null };
}
// --- PURE MEMORY JUMP HELPERS END ---

type MemoryTab = "facts" | "loops" | "diary" | "activity" | "knowledge" | "graph" | "recall";

const CATEGORIES = ["facts", "preferences", "goals", "projects", "decisions", "workflows", "habits", "entities"];

interface MemoryReplayDrawerProps {
  state: ReplayDrawerState;
  onClose: () => void;
  onRetry: () => void;
  onSelectTab: (tab: ReplayDrawerTab) => void;
  onSelectMemoryId: (mem: ReplayMemorySummary) => void;
  onFilterDate: (dateKey: string) => void;
  onPrev?: () => void;
  onNext?: () => void;
  positionLabel?: string;
}

function MemoryReplayDrawer({
  state,
  onClose,
  onRetry,
  onSelectTab,
  onSelectMemoryId,
  onFilterDate,
  onPrev,
  onNext,
  positionLabel,
}: MemoryReplayDrawerProps) {
  if (!state.open || !state.memory) return null;

  const activeMemory = state.data?.memory ?? state.memory;
  const dateKey = activeMemory.date_key || toMemoryDateKey(activeMemory.created_at);
  const turns = state.data?.turns ?? [];
  const chunks = state.data?.retrieved_chunks ?? [];
  const toolCalls = state.data?.tool_calls ?? [];
  const reasoning = state.data?.reasoning_trace ?? [];
  const related = state.data?.related_memories ?? [];

  const drawerTabs: Array<{ id: ReplayDrawerTab; label: string; count: number; icon: typeof MessageSquare }> = [
    { id: "conversation", label: "Conversation", count: turns.length, icon: MessageSquare },
    { id: "chunks", label: "Retrieved Chunks", count: chunks.length, icon: FileCode2 },
    { id: "tools", label: "Tool Calls", count: toolCalls.length, icon: Wrench },
    { id: "reasoning", label: "Reasoning Trace", count: reasoning.length, icon: Cpu },
  ];

  const stepTone = (kind: string) => {
    if (kind === "provenance") return "text-[var(--accent)] bg-[var(--accent-soft)] border-[var(--accent)]/30";
    if (kind === "tool_reasoning") return "text-[var(--warn)] bg-[var(--warn)]/10 border-[var(--warn)]/30";
    if (kind === "rag_retrieval") return "text-[var(--accent-2)] bg-[var(--accent-2)]/10 border-[var(--accent-2)]/30";
    if (kind === "diary_context") return "text-[var(--ok)] bg-[var(--ok)]/10 border-[var(--ok)]/30";
    return "text-[var(--text-secondary)] bg-[var(--bg-panel)] border-[var(--border-subtle)]";
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div
        className="fixed inset-0 bg-black/55 backdrop-blur-xs"
        onClick={onClose}
        aria-hidden="true"
      />
      <aside
        role="dialog"
        aria-modal="true"
        aria-label="Memory Scenario Replay Drawer"
        className="relative z-10 w-full max-w-2xl h-full bg-[var(--bg-elevated)] border-l border-[var(--border-subtle)] shadow-2xl flex flex-col text-xs"
      >
        {/* Header */}
        <div className="px-4 py-3 border-b border-[var(--border-subtle)] flex items-start justify-between gap-3 shrink-0">
          <div className="space-y-1.5 min-w-0">
            <div className="flex items-center gap-1.5 flex-wrap">
              <History className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
              <span className="font-semibold text-[var(--text-primary)]">Scenario Replay</span>
              <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] text-[10px] font-mono capitalize">
                {activeMemory.category || "facts"}
              </span>
              {activeMemory.provenance && (
                <span className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-secondary)]">
                  {activeMemory.provenance}
                </span>
              )}
              {typeof activeMemory.importance === "number" && (
                <span className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-muted)]">
                  imp {activeMemory.importance}/10
                </span>
              )}
              {dateKey && (
                <span className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] font-mono text-[var(--text-muted)] inline-flex items-center gap-1">
                  <Calendar className="w-2.5 h-2.5" />
                  {dateKey}
                </span>
              )}
            </div>
            {state.data?.thread && (
              <div className="text-[11px] text-[var(--text-muted)] inline-flex items-center gap-1.5">
                <MessageSquare className="w-3 h-3" />
                <span>Thread:</span>
                <span className="text-[var(--text-secondary)] font-medium truncate max-w-[320px]">
                  {state.data.thread.title}
                </span>
              </div>
            )}
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {positionLabel && (
              <span className="text-[10px] font-mono text-[var(--text-muted)] mr-1">{positionLabel}</span>
            )}
            <button
              type="button"
              disabled={!onPrev}
              onClick={onPrev}
              aria-label="Previous memory"
              title="Previous memory"
              className="p-1.5 rounded-lg border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] disabled:opacity-35"
            >
              <ChevronLeft className="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              disabled={!onNext}
              onClick={onNext}
              aria-label="Next memory"
              title="Next memory"
              className="p-1.5 rounded-lg border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] disabled:opacity-35"
            >
              <ChevronRight className="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close replay drawer"
              title="Close replay drawer"
              className="p-1.5 rounded-lg border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {/* Highlighted Memory Callout */}
        <div className="px-4 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-base)]/60 shrink-0">
          <div className="p-3 rounded-xl border border-[var(--accent)]/35 bg-[var(--accent-soft)]/40 space-y-1">
            <div className="flex items-center justify-between gap-2 text-[10px] font-mono text-[var(--accent)]">
              <span>MEMORY #{activeMemory.id}</span>
              <span>{formatMemoryTimestamp(activeMemory.iso_ts || activeMemory.created_at)}</span>
            </div>
            <div className="text-[var(--text-primary)] leading-relaxed select-text">{activeMemory.content}</div>
          </div>
        </div>

        {/* Drawer Tabs */}
        <div className="px-4 py-2 border-b border-[var(--border-subtle)] flex items-center gap-1 overflow-x-auto shrink-0">
          {drawerTabs.map((t) => {
            const Icon = t.icon;
            const active = state.activeTab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => onSelectTab(t.id)}
                className={`px-2.5 py-1.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 shrink-0 transition border ${
                  active
                    ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                    : "border-transparent text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {t.label}
                <span className="font-mono text-[10px] opacity-75">{t.count}</span>
              </button>
            );
          })}
        </div>

        {/* Drawer Body */}
        <div className="flex-1 overflow-y-auto p-4 space-y-3">
          {state.loading && (
            <div className="p-10 flex items-center justify-center gap-2 text-[var(--text-muted)]">
              <Loader2 className="w-4 h-4 animate-spin text-[var(--accent)]" />
              Reconstructing scenario replay...
            </div>
          )}

          {!state.loading && state.error && (
            <div className="p-4 rounded-xl bg-[var(--danger)]/15 border border-[var(--danger)]/35 text-[var(--danger)] flex items-center justify-between gap-3">
              <span>{state.error}</span>
              <button
                type="button"
                onClick={onRetry}
                className="px-2.5 py-1 rounded-lg bg-[var(--danger)] text-white text-[11px] font-semibold shrink-0"
              >
                Retry
              </button>
            </div>
          )}

          {!state.loading && !state.error && state.activeTab === "conversation" && (
            turns.length === 0 ? (
              <div className="p-8 rounded-xl glass-card text-center text-[var(--text-muted)]">
                No conversation turns were recorded near this memory.
              </div>
            ) : (
              <div className="space-y-2.5">
                {turns.map((turn, idx) => {
                  const isUser = turn.role === "user";
                  const isAnchor = Boolean(turn.is_anchor);
                  const turnTools = Array.isArray(turn.tool_traces) ? turn.tool_traces : [];
                  return (
                    <div
                      key={`${turn.id ?? idx}-${idx}`}
                      className={`p-3 rounded-xl border space-y-1.5 ${
                        isAnchor
                          ? "border-[var(--accent)]/60 bg-[var(--accent-soft)]/30"
                          : isUser
                            ? "border-[var(--border-subtle)] bg-[var(--bg-panel)]"
                            : "border-[var(--border-subtle)] bg-[var(--bg-base)]"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <div className="flex items-center gap-1.5">
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-semibold uppercase ${
                              isUser
                                ? "bg-[var(--accent-2)]/15 text-[var(--accent-2)]"
                                : turn.role === "assistant"
                                  ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                                  : "bg-[var(--bg-hover)] text-[var(--text-muted)]"
                            }`}
                          >
                            {isUser ? "User" : turn.role === "assistant" ? "Kiri" : turn.role}
                          </span>
                          {turn.model && (
                            <span className="text-[10px] font-mono text-[var(--text-muted)]">{turn.model}</span>
                          )}
                          {isAnchor && (
                            <span className="px-1.5 py-0.5 rounded-full bg-[var(--accent)] text-white text-[9.5px] font-semibold inline-flex items-center gap-1">
                              <Sparkles className="w-2.5 h-2.5" />
                              Memory formed here
                            </span>
                          )}
                        </div>
                        <span className="text-[10px] font-mono text-[var(--text-muted)] inline-flex items-center gap-1">
                          <Clock className="w-2.5 h-2.5" />
                          {formatMemoryTimestamp(turn.iso_ts || turn.created_at)}
                        </span>
                      </div>

                      <div className="text-[var(--text-primary)] whitespace-pre-wrap leading-relaxed select-text">
                        {turn.content}
                      </div>

                      {(turn.subvocal || turnTools.length > 0) && (
                        <div className="pt-1 flex flex-wrap gap-1.5">
                          {turn.subvocal && (
                            <span className="px-2 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10px] text-[var(--text-secondary)] italic">
                              Thought: {turn.subvocal}
                            </span>
                          )}
                          {turnTools.map((tr, ti) => (
                            <span
                              key={`${String(tr.trace_id || ti)}-${ti}`}
                              className="px-1.5 py-0.5 rounded bg-[var(--warn)]/10 border border-[var(--warn)]/25 text-[10px] font-mono text-[var(--warn)]"
                            >
                              {String(tr.tool_name || "tool")} ({String(tr.status || "ok")})
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )
          )}

          {!state.loading && !state.error && state.activeTab === "chunks" && (
            chunks.length === 0 ? (
              <div className="p-8 rounded-xl glass-card text-center text-[var(--text-muted)]">
                No retrieved knowledge chunks matched this memory.
              </div>
            ) : (
              <div className="space-y-2.5">
                {chunks.map((hit, i) => (
                  <div
                    key={`${hit.file_path}:${hit.start_line}:${i}`}
                    className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2 text-[10.5px] font-mono">
                      <span className="text-[var(--accent-2)] truncate">
                        {hit.file_path || "chunk"}
                        {hit.symbol ? ` :: ${hit.symbol}` : ""}
                        {hit.start_line ? ` (L${hit.start_line}-${hit.end_line || hit.start_line})` : ""}
                      </span>
                      <div className="flex items-center gap-1.5 shrink-0">
                        {typeof hit.score === "number" && (
                          <span className="text-[var(--text-muted)]">{hit.score.toFixed(3)}</span>
                        )}
                        <span className="px-1.5 py-0.5 rounded bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[9.5px] text-[var(--text-secondary)]">
                          {hit.source || "indexer"}
                        </span>
                      </div>
                    </div>
                    <pre className="font-mono text-[11px] text-[var(--text-secondary)] whitespace-pre-wrap max-h-40 overflow-y-auto select-text">
                      {hit.content}
                    </pre>
                  </div>
                ))}
              </div>
            )
          )}

          {!state.loading && !state.error && state.activeTab === "tools" && (
            toolCalls.length === 0 ? (
              <div className="p-8 rounded-xl glass-card text-center text-[var(--text-muted)]">
                No tool calls recorded in the matched conversation turns.
              </div>
            ) : (
              <div className="space-y-2.5">
                {toolCalls.map((tc, i) => (
                  <div
                    key={`${tc.trace_id || tc.tool_name}-${i}`}
                    className="p-3 rounded-xl bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2 text-[11px] font-mono">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="font-semibold text-[var(--text-primary)] truncate">{tc.tool_name}</span>
                        <span
                          className={`px-1.5 py-0.5 rounded text-[9.5px] uppercase ${
                            tc.status === "err" || tc.status === "error"
                              ? "bg-[var(--danger)]/15 text-[var(--danger)]"
                              : "bg-[var(--ok)]/15 text-[var(--ok)]"
                          }`}
                        >
                          {tc.status || "ok"}
                        </span>
                      </div>
                      <span className="text-[10px] text-[var(--text-muted)] shrink-0">
                        {tc.duration_ms ? `${tc.duration_ms}ms` : ""}
                      </span>
                    </div>
                    {tc.summary && (
                      <div className="text-[11px] text-[var(--text-secondary)]">{tc.summary}</div>
                    )}
                    {tc.args_preview && (
                      <pre className="p-2 rounded-lg bg-[var(--bg-panel)] font-mono text-[10.5px] text-[var(--text-muted)] whitespace-pre-wrap max-h-24 overflow-y-auto select-text">
                        {tc.args_preview}
                      </pre>
                    )}
                    {tc.output_preview && (
                      <pre className="p-2 rounded-lg bg-[var(--bg-panel)] font-mono text-[10.5px] text-[var(--text-secondary)] whitespace-pre-wrap max-h-36 overflow-y-auto select-text">
                        {tc.output_preview}
                      </pre>
                    )}
                  </div>
                ))}
              </div>
            )
          )}

          {!state.loading && !state.error && state.activeTab === "reasoning" && (
            reasoning.length === 0 ? (
              <div className="p-8 rounded-xl glass-card text-center text-[var(--text-muted)]">
                No reasoning trace available for this memory.
              </div>
            ) : (
              <ol className="space-y-2 border-l border-[var(--border-subtle)] pl-4 ml-2">
                {reasoning.map((step) => (
                  <li key={`${step.step}-${step.kind}`} className="relative space-y-1">
                    <span className="absolute -left-[22px] top-1 w-4 h-4 rounded-full bg-[var(--bg-elevated)] border border-[var(--accent)]/60 text-[9px] font-mono text-[var(--accent)] flex items-center justify-center">
                      {step.step}
                    </span>
                    <div className="p-2.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] space-y-1">
                      <div className="flex items-center justify-between gap-2 flex-wrap">
                        <div className="flex items-center gap-1.5">
                          <span className={`px-1.5 py-0.5 rounded border text-[9.5px] font-mono ${stepTone(step.kind)}`}>
                            {step.kind}
                          </span>
                          <span className="font-semibold text-[var(--text-primary)]">{step.label}</span>
                        </div>
                        {step.ts && (
                          <span className="text-[10px] font-mono text-[var(--text-muted)]">
                            {formatMemoryTimestamp(step.ts)}
                          </span>
                        )}
                      </div>
                      {step.detail && (
                        <div className="text-[11px] text-[var(--text-secondary)] whitespace-pre-wrap leading-relaxed select-text">
                          {step.detail}
                        </div>
                      )}
                    </div>
                  </li>
                ))}
              </ol>
            )
          )}
        </div>

        {/* Footer */}
        <div className="px-4 py-2.5 border-t border-[var(--border-subtle)] bg-[var(--bg-base)]/60 flex flex-wrap items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-1.5 flex-wrap min-w-0">
            {related.length > 0 && (
              <>
                <span className="text-[10px] font-mono text-[var(--text-muted)]">Same day:</span>
                {related.map((rm) => (
                  <button
                    key={rm.id}
                    type="button"
                    onClick={() => onSelectMemoryId(rm)}
                    className="px-2 py-0.5 rounded-full bg-[var(--bg-panel)] border border-[var(--border-subtle)] text-[10.5px] text-[var(--text-secondary)] hover:border-[var(--accent)]/40 hover:text-[var(--accent)] truncate max-w-[160px]"
                    title={rm.content}
                  >
                    #{rm.id} {rm.content}
                  </button>
                ))}
              </>
            )}
          </div>
          {dateKey && (
            <button
              type="button"
              onClick={() => {
                onFilterDate(dateKey);
                onClose();
              }}
              className="px-2.5 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] text-[10.5px] font-medium inline-flex items-center gap-1 shrink-0 hover:opacity-90"
            >
              <Calendar className="w-3 h-3" />
              Filter to {dateKey}
            </button>
          )}
        </div>
      </aside>
    </div>
  );
}

export function MemoryJournalView() {
  const [tab, setTab] = useState<MemoryTab>("facts");
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<string>("all");
  const [dateFilter, setDateFilter] = useState<string>("all");
  const [memories, setMemories] = useState<MemoryRecordItem[]>([]);
  const [openLoops, setOpenLoops] = useState<OpenLoopItem[]>([]);
  const [diary, setDiary] = useState<Array<Record<string, unknown>>>([]);
  const [activity, setActivity] = useState<Array<Record<string, unknown>>>([]);
  const [drawer, dispatchDrawer] = useReducer(replayDrawerReducer, INITIAL_REPLAY_DRAWER_STATE);
  const replayAbortRef = useRef<AbortController | null>(null);
  const [loadedQuery, setLoadedQuery] = useState<string | null>(null);
  const [pendingJump, setPendingJump] = useState<MemoryJournalJumpPayload | null>(null);
  const [highlightedEntryKey, setHighlightedEntryKey] = useState<string | null>(null);
  const entryRowRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const pendingScrollKeyRef = useRef<string | null>(null);

  const [newContent, setNewContent] = useState("");
  const [newCategory, setNewCategory] = useState("facts");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState("");

  // v6 Knowledge & Codebase RAG state
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const v6IndexerMsg = useWorkbenchStore((s) => s.v6Progress.indexer);
  const [ragStatus, setRagStatus] = useState<KnowledgeStatus>({});
  const [ragFolders, setRagFolders] = useState<KnowledgeFolder[]>([]);
  const [ragIndexing, setRagIndexing] = useState(false);
  const [ragQuery, setRagQuery] = useState("");
  const [ragHits, setRagHits] = useState<KnowledgeSearchHit[]>([]);
  const [ragSearching, setRagSearching] = useState(false);
  const [folderPathDraft, setFolderPathDraft] = useState("");
  const [folderLabelDraft, setFolderLabelDraft] = useState("");
  const [ragError, setRagError] = useState<string | null>(null);

  const loadKnowledge = async () => {
    try {
      const res = await api.knowledgeStatus();
      setRagStatus(res.status || {});
      setRagFolders(res.folders || res.status?.folders || []);
    } catch {
      // ignore if indexer unavailable
    }
  };

  useEffect(() => {
    if (tab === "knowledge") {
      void loadKnowledge();
    }
  }, [tab]);

  const triggerIndexWorkspace = async () => {
    setRagIndexing(true);
    setRagError(null);
    try {
      await api.knowledgeIndex({ workspace: activeWorkspace || undefined, kind: "workspace" });
      await loadKnowledge();
    } catch (err) {
      setRagError(err instanceof Error ? err.message : "Indexing failed");
    } finally {
      setRagIndexing(false);
    }
  };

  const addKnowledgeFolder = async () => {
    if (!folderPathDraft.trim()) return;
    setRagError(null);
    try {
      await api.knowledgeAddFolder({
        path: folderPathDraft.trim(),
        label: folderLabelDraft.trim() || undefined,
        kind: "docs",
      });
      setFolderPathDraft("");
      setFolderLabelDraft("");
      await loadKnowledge();
    } catch (err) {
      setRagError(err instanceof Error ? err.message : "Failed to add folder");
    }
  };

  const runRagSearch = async () => {
    if (!ragQuery.trim()) return;
    setRagSearching(true);
    setRagError(null);
    try {
      const res = await api.knowledgeSearch({
        query: ragQuery.trim(),
        workspace: activeWorkspace || undefined,
        top_k: 10,
      });
      setRagHits(res.results || []);
    } catch (err) {
      setRagError(err instanceof Error ? err.message : "Search failed");
    } finally {
      setRagSearching(false);
    }
  };

  const load = async (q = "") => {
    try {
      const res = await api.getMemory(q);
      setMemories(res.memories || []);
      setOpenLoops(res.open_loops || []);
      setDiary(res.diary || []);
      setActivity(res.activity || []);
    } finally {
      setLoadedQuery(q);
    }
  };

  useEffect(() => {
    const t = window.setTimeout(() => void load(query), 180);
    return () => window.clearTimeout(t);
  }, [query]);

  const openReplay = useCallback(async (memory: ReplayMemorySummary) => {
    if (replayAbortRef.current) {
      replayAbortRef.current.abort();
    }
    const ctrl = new AbortController();
    replayAbortRef.current = ctrl;
    dispatchDrawer({ type: "OPEN", memory });
    try {
      const res = await fetch(`/api/memory/replay/${encodeURIComponent(String(memory.id))}`, {
        signal: ctrl.signal,
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => res.statusText);
        throw new Error(`HTTP ${res.status}: ${errText || res.statusText}`);
      }
      const data = (await res.json()) as MemoryReplayPayload & { error?: string };
      if (!data.ok) {
        throw new Error(data.error || "Failed to load memory replay");
      }
      if (!ctrl.signal.aborted) {
        dispatchDrawer({ type: "LOAD_SUCCESS", data });
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      if (!ctrl.signal.aborted) {
        dispatchDrawer({
          type: "LOAD_ERROR",
          error: err instanceof Error ? err.message : "Failed to load memory replay",
        });
      }
    }
  }, []);

  const closeReplay = useCallback(() => {
    if (replayAbortRef.current) {
      replayAbortRef.current.abort();
      replayAbortRef.current = null;
    }
    dispatchDrawer({ type: "CLOSE" });
  }, []);

  useEffect(() => {
    if (!drawer.open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeReplay();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [drawer.open, closeReplay]);

  useEffect(() => {
    return () => {
      if (replayAbortRef.current) {
        replayAbortRef.current.abort();
      }
    };
  }, []);

  const clearStoredPendingJump = useCallback(() => {
    try {
      window.history.replaceState(
        stripMemoryJournalJumpHistoryState(window.history.state),
        "",
        stripMemoryJournalJumpParams(window.location.href)
      );
    } catch {
      // ignore history API errors in restricted environments
    }
    try {
      window.sessionStorage.removeItem(MEMORY_JOURNAL_JUMP_STORAGE_KEY);
    } catch {
      // ignore storage errors
    }
  }, []);

  const activateJump = useCallback(
    (payload: MemoryJournalJumpPayload) => {
      clearStoredPendingJump();
      setTab(payload.tab);
      if (payload.tab === "facts") {
        setCategoryFilter("all");
        setDateFilter("all");
        if (payload.entryId !== null) {
          setQuery("");
        } else if (payload.query) {
          setQuery(payload.query);
        }
      }
      setPendingJump(payload);
    },
    [clearStoredPendingJump]
  );

  useEffect(() => {
    let storageRaw: string | null = null;
    try {
      storageRaw = window.sessionStorage.getItem(MEMORY_JOURNAL_JUMP_STORAGE_KEY);
    } catch {
      storageRaw = null;
    }
    const initial = readPendingMemoryJournalJump(window.location.search, window.history.state, storageRaw);
    if (initial) {
      activateJump(initial);
    }
    const onJumpEvent = (ev: Event) => {
      const payload = parseMemoryJournalJumpPayload((ev as CustomEvent).detail);
      if (payload) {
        activateJump(payload);
      }
    };
    window.addEventListener(MEMORY_JOURNAL_JUMP_EVENT, onJumpEvent);
    return () => window.removeEventListener(MEMORY_JOURNAL_JUMP_EVENT, onJumpEvent);
  }, [activateJump]);

  useEffect(() => {
    if (!pendingJump) return;
    if (pendingJump.tab === "graph") {
      setPendingJump(null);
      return;
    }
    if (loadedQuery !== query) return;
    const selection = selectJumpedMemoryEntry(memories, pendingJump);
    if (selection.shouldResetFilters) {
      setCategoryFilter("all");
      setDateFilter("all");
    }
    if (pendingJump.tab === "facts") {
      const target = selection.matched ?? selection.fallbackMemory;
      if (target) {
        void openReplay(target);
      }
    }
    if (selection.scrollKey) {
      pendingScrollKeyRef.current = selection.scrollKey;
      setHighlightedEntryKey(selection.scrollKey);
    }
    setPendingJump(null);
  }, [pendingJump, loadedQuery, query, memories, openReplay]);

  const categoriesPresent = useMemo(
    () => Array.from(new Set(memories.map((m) => m.category || "facts"))),
    [memories]
  );

  const dateChips = useMemo(() => collectMemoryDateChips(memories), [memories]);

  const visibleMemories = useMemo(() => {
    const byCat = memories.filter(
      (m) => categoryFilter === "all" || (m.category || "facts") === categoryFilter
    );
    return filterMemoriesByDate(byCat, dateFilter).sort((a, b) => {
      const pinDiff = Number(Boolean(b.pinned)) - Number(Boolean(a.pinned));
      if (pinDiff !== 0) return pinDiff;
      return (toMemoryEpochMs(b.created_at) ?? 0) - (toMemoryEpochMs(a.created_at) ?? 0);
    });
  }, [memories, categoryFilter, dateFilter]);

  const activeReplayIdx = useMemo(() => {
    if (!drawer.open || !drawer.memory) return -1;
    return visibleMemories.findIndex((m) => m.id === drawer.memory?.id);
  }, [drawer.open, drawer.memory, visibleMemories]);

  useEffect(() => {
    const key = pendingScrollKeyRef.current;
    if (!key) return;
    const el = entryRowRefs.current.get(key);
    if (!el) return;
    pendingScrollKeyRef.current = null;
    window.requestAnimationFrame(() => {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  }, [highlightedEntryKey, tab, visibleMemories, activity]);

  useEffect(() => {
    if (!highlightedEntryKey) return;
    const t = window.setTimeout(() => setHighlightedEntryKey(null), 3500);
    return () => window.clearTimeout(t);
  }, [highlightedEntryKey]);

  const addFact = async () => {
    if (!newContent.trim()) return;
    await api.createMemory({ category: newCategory, content: newContent.trim(), importance: 7 });
    setNewContent("");
    await load(query);
  };

  const tabs: Array<{ id: MemoryTab; label: string; count: number }> = [
    { id: "facts", label: "Facts & Preferences", count: memories.length },
    { id: "recall", label: "Photographic Recall", count: 0 },
    { id: "graph", label: "Graph & Learning", count: 0 },
    { id: "knowledge", label: "Knowledge & Codebase RAG", count: Number(ragStatus.chunks ?? ragStatus.chunk_count ?? 0) },
    { id: "loops", label: "Open Loops", count: openLoops.length },
    { id: "diary", label: "Episodic Diary", count: diary.length },
    { id: "activity", label: "Activity Audit", count: activity.length },
  ];

  return (
    <div className="flex-1 flex flex-col min-h-0 bg-[var(--bg-base)]">
      {/* Header */}
      <div className="px-5 py-3 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-wrap items-center justify-between gap-3 shrink-0">
        <div className="flex items-center gap-3 flex-wrap">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">Memory Vault</h2>
          <div className="flex items-center p-0.5 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
            {tabs.map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`px-2.5 py-1 rounded-lg text-[11.5px] font-medium transition ${
                  tab === t.id
                    ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                {t.label} <span className="font-mono text-[10px] opacity-65 ml-0.5">{t.count}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center gap-1.5 px-2.5 h-8 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)]">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Live search memory..."
            className="bg-transparent text-xs outline-none w-48"
          />
          {query && (
            <button type="button" onClick={() => setQuery("")} className="text-[var(--text-muted)]">
              <X className="w-3 h-3" />
            </button>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
        {/* FACTS */}
        {tab === "facts" && (
          <>
            <div className="p-3 rounded-xl glass-card flex flex-wrap gap-2">
              <select
                value={newCategory}
                onChange={(e) => setNewCategory(e.target.value)}
                className="px-2.5 py-1.5 rounded-lg bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] outline-none capitalize"
              >
                {CATEGORIES.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
              <input
                value={newContent}
                onChange={(e) => setNewContent(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void addFact();
                }}
                placeholder="Add a durable fact, coding preference, or project decision..."
                className="flex-1 min-w-[200px] px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
              />
              <button
                type="button"
                onClick={() => void addFact()}
                className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
              >
                <Plus className="w-3.5 h-3.5" /> Add Fact
              </button>
            </div>

            {categoriesPresent.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {["all", ...categoriesPresent].map((cat) => (
                  <button
                    key={cat}
                    type="button"
                    onClick={() => setCategoryFilter(cat)}
                    className={`px-2.5 py-1 rounded-full text-[11px] font-medium capitalize border transition ${
                      categoryFilter === cat
                        ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                        : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)]"
                    }`}
                  >
                    {cat}
                  </button>
                ))}
              </div>
            )}

            {/* Timeline Date-Filter Chips */}
            <div
              className="flex flex-wrap items-center justify-between gap-2"
              role="group"
              aria-label="Timeline date filter"
            >
              <div className="flex flex-wrap items-center gap-1.5">
                <Calendar className="w-3.5 h-3.5 text-[var(--text-muted)] mr-0.5" />
                {[
                  { id: "all", label: "All Dates" },
                  { id: "today", label: "Today" },
                  { id: "7d", label: "Last 7d" },
                  { id: "30d", label: "Last 30d" },
                ].map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    aria-pressed={dateFilter === preset.id}
                    onClick={() => setDateFilter(preset.id)}
                    className={`px-2.5 py-1 rounded-full text-[11px] font-medium border transition ${
                      dateFilter === preset.id
                        ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                        : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {preset.label}
                  </button>
                ))}
                {dateChips.slice(0, 10).map((chip) => (
                  <button
                    key={chip.key}
                    type="button"
                    aria-pressed={dateFilter === chip.key}
                    onClick={() => setDateFilter(chip.key)}
                    className={`px-2.5 py-1 rounded-full text-[11px] font-mono border transition inline-flex items-center gap-1 ${
                      dateFilter === chip.key
                        ? "bg-[var(--accent-soft)] border-[var(--accent)]/40 text-[var(--accent)]"
                        : "bg-[var(--bg-panel)] border-[var(--border-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {chip.label}
                    <span className="opacity-65">{chip.count}</span>
                  </button>
                ))}
              </div>
              <span className="text-[10.5px] font-mono text-[var(--text-muted)]">
                Showing {visibleMemories.length} of {memories.length}
              </span>
            </div>

            <div className="space-y-1.5">
              {visibleMemories.length === 0 ? (
                <div className="p-8 rounded-xl glass-card text-center space-y-2 text-[var(--text-muted)]">
                  <div>No memories match the active filters.</div>
                  {(categoryFilter !== "all" || dateFilter !== "all") && (
                    <button
                      type="button"
                      onClick={() => {
                        setCategoryFilter("all");
                        setDateFilter("all");
                      }}
                      className="px-3 py-1 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] text-[11px] font-medium"
                    >
                      Reset filters
                    </button>
                  )}
                </div>
              ) : (
                visibleMemories.map((m) => {
                  const isPinned = Boolean(m.pinned);
                  const isEditing = editingId === m.id;
                  const isSelected = drawer.open && drawer.memory?.id === m.id;
                  const memDateKey = toMemoryDateKey(m.created_at);
                  const rowKey = "memory:" + String(m.id);
                  const isJumped = highlightedEntryKey === rowKey;
                  return (
                    <div
                      key={m.id}
                      data-memory-entry-id={m.id}
                      data-jumped={isJumped ? "true" : undefined}
                      ref={(el) => {
                        if (el) entryRowRefs.current.set(rowKey, el);
                        else entryRowRefs.current.delete(rowKey);
                      }}
                      onClick={() => {
                        if (!isEditing) void openReplay(m);
                      }}
                      className={`p-3 rounded-xl glass-card flex items-center justify-between gap-3 cursor-pointer transition hover:border-[var(--accent)]/40 ${
                        isJumped
                          ? "border-[var(--accent)] ring-2 ring-[var(--accent)]/50 bg-[var(--accent-soft)]/25"
                          : isSelected
                            ? "border-[var(--accent)] ring-1 ring-[var(--accent)]/30"
                            : isPinned
                              ? "border-[var(--accent)]/40"
                              : ""
                      }`}
                    >
                      <div className="flex-1 min-w-0 flex items-center gap-2.5">
                        <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] text-[10px] font-mono capitalize shrink-0">
                          {m.category || "fact"}
                        </span>
                        {isEditing ? (
                          <input
                            autoFocus
                            value={editDraft}
                            onClick={(e) => e.stopPropagation()}
                            onChange={(e) => setEditDraft(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") {
                                setEditingId(null);
                                void api.updateMemory(m.id, { content: editDraft }).then(() => load(query));
                              } else if (e.key === "Escape") {
                                setEditingId(null);
                              }
                            }}
                            className="flex-1 px-2 py-1 rounded bg-[var(--bg-base)] border border-[var(--accent)] outline-none"
                          />
                        ) : (
                          <span className="text-[var(--text-primary)] select-text truncate">{m.content}</span>
                        )}
                      </div>

                      <div className="flex items-center gap-1.5 shrink-0">
                        {memDateKey && !isEditing && (
                          <span className="hidden sm:inline text-[10px] font-mono text-[var(--text-muted)] mr-1">
                            {memDateKey}
                          </span>
                        )}
                        {isEditing ? (
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              setEditingId(null);
                              void api.updateMemory(m.id, { content: editDraft }).then(() => load(query));
                            }}
                            className="p-1 text-[var(--ok)]"
                          >
                            <Check className="w-3.5 h-3.5" />
                          </button>
                        ) : (
                          <>
                            <button
                              type="button"
                              aria-label={`Replay memory ${m.id}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                void openReplay(m);
                              }}
                              className="px-2 py-1 rounded-lg bg-[var(--accent-soft)]/70 hover:bg-[var(--accent-soft)] text-[var(--accent)] text-[10.5px] font-medium inline-flex items-center gap-1"
                              title="Replay memory scenario"
                            >
                              <History className="w-3 h-3" /> Replay
                            </button>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                void api.updateMemory(m.id, { pinned: !isPinned }).then(() => load(query));
                              }}
                              className={`p-1 rounded hover:bg-[var(--bg-hover)] ${isPinned ? "text-[var(--accent)]" : "text-[var(--text-muted)]"}`}
                              title={isPinned ? "Unpin memory" : "Pin memory"}
                            >
                              <Pin className="w-3.5 h-3.5" />
                            </button>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation();
                                setEditingId(m.id);
                                setEditDraft(m.content);
                              }}
                              className="p-1 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                              title="Edit memory"
                            >
                              <Pencil className="w-3.5 h-3.5" />
                            </button>
                          </>
                        )}
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            void api.deleteMemory(m.id).then(() => load(query));
                          }}
                          className="p-1 rounded hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                          title="Forget memory"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </>
        )}

        {/* OPEN LOOPS */}
        {tab === "loops" && (
          <div className="space-y-2">
            {openLoops.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No open loops tracked right now.</div>
            ) : (
              openLoops.map((loop) => (
                <div key={loop.id} className="p-3.5 rounded-xl glass-card flex items-center justify-between gap-3">
                  <div className="min-w-0 space-y-0.5">
                    <div className="font-medium text-[var(--text-primary)]">
                      {loop.topic || loop.summary || loop.content || `Loop #${loop.id}`}
                    </div>
                    {loop.summary && loop.topic && (
                      <div className="text-[11px] text-[var(--text-secondary)]">{loop.summary}</div>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => void api.resolveOpenLoop(loop.id, "resolved").then(() => load(query))}
                      className="px-2.5 py-1 rounded-lg bg-[var(--ok)]/15 text-[var(--ok)] font-medium inline-flex items-center gap-1 hover:bg-[var(--ok)]/25"
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" /> Resolve
                    </button>
                    <button
                      type="button"
                      onClick={() => void api.resolveOpenLoop(loop.id, "dismissed").then(() => load(query))}
                      className="px-2 py-1 rounded-lg hover:bg-[var(--bg-hover)] text-[var(--text-muted)]"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        )}

        {/* EPISODIC DIARY */}
        {tab === "diary" && (
          <div className="space-y-2">
            {diary.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No diary entries recorded yet.</div>
            ) : (
              diary.map((d, i) => (
                <div key={String(d.id || i)} className="p-4 rounded-xl glass-card space-y-1">
                  <div className="text-[10.5px] font-mono text-[var(--text-muted)]">{String(d.created_at || d.day_key || "")}</div>
                  <div className="text-[var(--text-primary)] leading-relaxed select-text">{String(d.summary || d.content || "")}</div>
                </div>
              ))
            )}
          </div>
        )}

        {/* PHOTOGRAPHIC RECALL */}
        {tab === "recall" && <RecallTimelineView />}

        {/* GRAPH & LEARNING */}
        {tab === "graph" && <KnowledgeGraphView />}

        {/* KNOWLEDGE & CODEBASE RAG */}
        {tab === "knowledge" && (
          <div className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="p-4 rounded-xl glass-card">
                <div className="text-[11px] text-[var(--text-muted)]">Indexed Files</div>
                <div className="text-xl font-bold font-mono mt-1">
                  {Number(ragStatus.files ?? ragStatus.file_count ?? 0)}
                </div>
              </div>
              <div className="p-4 rounded-xl glass-card">
                <div className="text-[11px] text-[var(--text-muted)]">AST &amp; Doc Chunks</div>
                <div className="text-xl font-bold font-mono mt-1 text-[var(--accent)]">
                  {Number(ragStatus.chunks ?? ragStatus.chunk_count ?? 0)}
                </div>
              </div>
              <div className="p-4 rounded-xl glass-card flex items-center justify-between gap-2">
                <div>
                  <div className="text-[11px] text-[var(--text-muted)]">Pinned Folders</div>
                  <div className="text-xl font-bold font-mono mt-1">{ragFolders.length}</div>
                </div>
                <button
                  type="button"
                  disabled={ragIndexing}
                  onClick={() => void triggerIndexWorkspace()}
                  className="px-3 py-2 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-50"
                >
                  {ragIndexing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5" />}
                  Index Workspace
                </button>
              </div>
            </div>

            {v6IndexerMsg && (
              <div className="px-3 py-2 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[11px]">
                {v6IndexerMsg}
              </div>
            )}
            {ragError && (
              <div className="px-3 py-2 rounded-lg bg-[var(--danger)]/15 text-[var(--danger)] text-[11px]">
                {ragError}
              </div>
            )}

            {/* Pinned Knowledge Folders */}
            <div className="p-4 rounded-xl glass-card space-y-3">
              <div className="font-semibold text-[var(--text-primary)] inline-flex items-center gap-1.5">
                <Database className="w-3.5 h-3.5 text-[var(--accent)]" />
                Pinned Knowledge Folders
              </div>
              <div className="flex flex-wrap gap-2">
                <input
                  value={folderPathDraft}
                  onChange={(e) => setFolderPathDraft(e.target.value)}
                  placeholder="Folder path (e.g. C:\Users\hp\Documents\Specs)"
                  className="flex-1 min-w-[220px] px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
                />
                <input
                  value={folderLabelDraft}
                  onChange={(e) => setFolderLabelDraft(e.target.value)}
                  placeholder="Label (optional)"
                  className="w-40 px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  onClick={() => void addKnowledgeFolder()}
                  className="px-3 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1"
                >
                  <FolderPlus className="w-3.5 h-3.5" /> Add Folder
                </button>
              </div>

              <div className="space-y-1.5">
                {ragFolders.length === 0 ? (
                  <div className="text-[11px] text-[var(--text-muted)]">
                    No pinned external doc folders yet. Index your workspace or pin a folder of Markdown/PDF/DOCX docs.
                  </div>
                ) : (
                  ragFolders.map((f) => (
                    <div
                      key={String(f.id)}
                      className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] flex items-center justify-between gap-2"
                    >
                      <div className="min-w-0">
                        <span className="font-semibold text-[var(--text-primary)] mr-2">{f.label || f.path}</span>
                        <span className="font-mono text-[10.5px] text-[var(--text-muted)]">{f.path}</span>
                      </div>
                      <button
                        type="button"
                        onClick={() => void api.knowledgeRemoveFolder(f.id).then(() => loadKnowledge())}
                        className="p-1 rounded hover:bg-[var(--danger)]/15 text-[var(--danger)]"
                        title="Remove pinned folder"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  ))
                )}
              </div>
            </div>

            {/* Instant Semantic Test Search */}
            <div className="p-4 rounded-xl glass-card space-y-3">
              <div className="font-semibold text-[var(--text-primary)]">Instant Hybrid Semantic Search</div>
              <div className="flex gap-2">
                <input
                  value={ragQuery}
                  onChange={(e) => setRagQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void runRagSearch();
                  }}
                  placeholder="Search symbols, functions, architecture docs..."
                  className="flex-1 px-3 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  disabled={ragSearching || !ragQuery.trim()}
                  onClick={() => void runRagSearch()}
                  className="px-3.5 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1.5 disabled:opacity-40"
                >
                  {ragSearching ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Search className="w-3.5 h-3.5" />}
                  Search RAG
                </button>
              </div>
              {ragHits.length > 0 && (
                <div className="space-y-2">
                  {ragHits.map((hit, i) => (
                    <div key={`${hit.file_path}:${hit.start_line}:${i}`} className="p-3 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] space-y-1">
                      <div className="flex items-center justify-between text-[11px] font-mono">
                        <span className="text-[var(--accent-2)] truncate">
                          {hit.file_path}
                          {hit.symbol ? ` :: ${hit.symbol}` : ""}
                          {hit.start_line ? ` (L${hit.start_line}-${hit.end_line || hit.start_line})` : ""}
                        </span>
                        {typeof hit.score === "number" && (
                          <span className="text-[var(--text-muted)] shrink-0">{hit.score.toFixed(3)}</span>
                        )}
                      </div>
                      <pre className="font-mono text-[11px] text-[var(--text-secondary)] whitespace-pre-wrap max-h-28 overflow-y-auto">
                        {hit.content}
                      </pre>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}

        {/* ACTIVITY AUDIT */}
        {tab === "activity" && (
          <div className="space-y-1.5">
            {activity.length === 0 ? (
              <div className="p-8 text-center text-[var(--text-muted)]">No recent activity logged.</div>
            ) : (
              activity.map((a, i) => {
                const targetIds = Array.isArray(a.target_ids) ? a.target_ids : [];
                const canRestore =
                  String(a.action_type || "").includes("forget") && targetIds.length > 0 && typeof targetIds[0] === "number";
                const actId = a.id !== undefined && a.id !== null ? String(a.id) : "";
                const actRowKey = actId ? "activity:" + actId : "";
                const isJumped = Boolean(actRowKey && highlightedEntryKey === actRowKey);
                return (
                  <div
                    key={String(a.id || i)}
                    data-memory-activity-id={actId || undefined}
                    data-jumped={isJumped ? "true" : undefined}
                    ref={(el) => {
                      if (!actRowKey) return;
                      if (el) entryRowRefs.current.set(actRowKey, el);
                      else entryRowRefs.current.delete(actRowKey);
                    }}
                    className={`px-3 py-2 rounded-lg bg-[var(--bg-panel)] border flex items-center justify-between gap-2 font-mono text-[11px] transition ${
                      isJumped
                        ? "border-[var(--accent)] ring-2 ring-[var(--accent)]/50 bg-[var(--accent-soft)]/25"
                        : "border-[var(--border-subtle)]"
                    }`}
                  >
                    <div className="truncate">
                      <span className="text-[var(--accent)] mr-2">[{String(a.action_type || "")}]</span>
                      <span className="text-[var(--text-primary)]">{String(a.summary || "")}</span>
                    </div>
                    {canRestore && (
                      <button
                        type="button"
                        onClick={() => void api.restoreMemory(targetIds[0] as number).then(() => load(query))}
                        className="px-2 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] inline-flex items-center gap-1 shrink-0"
                      >
                        <RotateCcw className="w-3 h-3" /> Restore
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>
        )}
      </div>

      <MemoryReplayDrawer
        state={drawer}
        onClose={closeReplay}
        onRetry={() => {
          if (drawer.memory) void openReplay(drawer.memory);
        }}
        onSelectTab={(nextTab) => dispatchDrawer({ type: "SET_TAB", tab: nextTab })}
        onSelectMemoryId={(mem) => void openReplay(mem)}
        onFilterDate={(dk) => {
          setTab("facts");
          setDateFilter(dk);
        }}
        onPrev={
          activeReplayIdx > 0
            ? () => void openReplay(visibleMemories[activeReplayIdx - 1])
            : undefined
        }
        onNext={
          activeReplayIdx >= 0 && activeReplayIdx < visibleMemories.length - 1
            ? () => void openReplay(visibleMemories[activeReplayIdx + 1])
            : undefined
        }
        positionLabel={
          activeReplayIdx >= 0 ? `${activeReplayIdx + 1}/${visibleMemories.length}` : undefined
        }
      />
    </div>
  );
}
