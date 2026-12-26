import type { CelestiaRunRecord, CelestiaTab } from "../../types";
import type {
  CelestiaDensity,
  CelestiaLayoutPreset,
  CelestiaModuleMeta,
  CelestiaSplitKind,
} from "./types";

export type CelestiaCommandGroup =
  | "Modules"
  | "Pantheon Chamber"
  | "Pantheon Dossier"
  | "Layout & Docks"
  | "Actions"
  | "Recent Operations"
  | (string & {});

export type CelestiaCommandIconKey =
  | "throne"
  | "conclaves"
  | "parliament"
  | "tot"
  | "foresight"
  | "evolver"
  | "arena"
  | "ouroboros"
  | "layout"
  | "split"
  | "sliders"
  | "panel-left"
  | "panel-right"
  | "panel-bottom"
  | "reset"
  | "plus"
  | "shield"
  | "scale"
  | "activity"
  | "search";

export type TextHighlightSpan = readonly [number, number];

export interface CelestiaCommandItem {
  id: string;
  group: CelestiaCommandGroup;
  label: string;
  hint?: string;
  keywords?: readonly string[];
  entityId?: string;
  iconKey?: CelestiaCommandIconKey;
  priority?: number;
  onSelect: () => void;
}

export interface CelestiaCommandMatch {
  item: CelestiaCommandItem;
  score: number;
  matches: TextHighlightSpan[];
  matchedField: "all" | "label" | "keyword" | "hint" | "group" | "multi";
}

export interface CelestiaCommandRegistry {
  register: (item: CelestiaCommandItem) => () => void;
  registerMany: (items: readonly CelestiaCommandItem[]) => () => void;
  unregister: (id: string) => boolean;
  has: (id: string) => boolean;
  get: (id: string) => CelestiaCommandItem | undefined;
  clear: () => void;
  list: () => CelestiaCommandItem[];
  search: (query: string) => CelestiaCommandMatch[];
}

export interface CelestiaEntityDescriptor {
  id: string;
  name: string;
  shortName?: string;
  title: string;
}

export interface CelestiaDefaultCommandsInput {
  modules: readonly CelestiaModuleMeta[];
  entities: readonly CelestiaEntityDescriptor[];
  adminMode: boolean;
  density: CelestiaDensity;
  pinnedSplitKind: CelestiaSplitKind;
  recentRuns?: readonly Pick<CelestiaRunRecord, "runId" | "label" | "phase" | "statusDetail">[];
}

export interface CelestiaCommandActionHandlers {
  closePalette: () => void;
  setCelestiaTab: (tab: CelestiaTab) => void;
  openChamber: (entityId: string) => void;
  inspectShade: (shadeId: string) => void;
  applyPreset: (preset: CelestiaLayoutPreset) => void;
  cycleLeftDock: () => void;
  toggleRightInspector: () => void;
  toggleBottomDrawer: (tab?: "operations" | "events" | "audit") => void;
  setDensity: (density: CelestiaDensity) => void;
  resetLayout: () => void;
  clearSplit: () => void;
  openConveneModal: () => void;
  openOversight: () => void;
  openShadeBrowser?: () => void;
  runOversightAudit: () => void;
  runOuroborosCycle: () => void;
  setAdminMode: (enabled: boolean) => void;
  openGlobalPalette?: () => void;
}

export interface CelestiaShortcutEventLike {
  key: string;
  code?: string;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
  shiftKey?: boolean;
}

export interface CelestiaShortcutContext {
  editable: boolean;
  quickPaletteOpen: boolean;
  hasActiveModal: boolean;
  hasMobileDrawer: boolean;
  bottomDrawerOpen?: boolean;
  inCelestiaDeck?: boolean;
}

export type CelestiaShortcutAction =
  | { type: "close_quick_palette" }
  | { type: "close_modal" }
  | { type: "close_mobile_drawers" }
  | { type: "close_bottom_drawer" }
  | { type: "blur_editable" }
  | { type: "toggle_quick_palette" }
  | { type: "switch_tab"; tab: CelestiaTab }
  | { type: "apply_preset"; preset: CelestiaLayoutPreset }
  | { type: "reset_layout" }
  | { type: "cycle_left_dock" }
  | { type: "toggle_right_inspector" }
  | { type: "toggle_bottom_drawer" }
  | { type: "open_chamber" }
  | { type: "toggle_split" };

export const CELESTIA_MODULE_BY_DIGIT: Readonly<Record<string, CelestiaTab>> = {
  Digit1: "throne",
  Digit2: "conclaves",
  Digit3: "tot",
  Digit4: "foresight",
  Digit5: "evolver",
  Digit6: "arena",
  Digit7: "ouroboros",
  Digit8: "parliament",
};

export const CELESTIA_MODULE_KEYWORDS: Readonly<Record<CelestiaTab, readonly string[]>> = {
  throne: ["throne", "shades", "sovereign", "decree", "edicts", "crown", "pantheon", "workspace"],
  conclaves: ["conclaves", "meetings", "logs", "audience", "council", "transcript", "drama", "workspace"],
  parliament: ["parliament", "petitions", "bills", "laws", "legislature", "votes", "factions", "heatmap", "workspace"],
  tot: ["tot", "tree", "thought", "reasoning", "branches", "logos", "reason", "workspace"],
  foresight: ["foresight", "neural", "predictions", "signals", "anticipate", "istaroth", "time", "workspace"],
  evolver: ["evolver", "evolution", "lab", "prompts", "lineage", "champions", "naberius", "life", "workspace"],
  arena: ["arena", "red", "blue", "duel", "bracket", "battle", "stress", "verification", "ronova", "death", "workspace"],
  ouroboros: ["ouroboros", "cycle", "metabolism", "immune", "sentinel", "vitality", "heal", "nodes", "workspace"],
};

const WORD_BOUNDARY_RE = /[\s/_\-.:&·()]/;

function isWordBoundary(lowerText: string, idx: number): boolean {
  return idx === 0 || WORD_BOUNDARY_RE.test(lowerText[idx - 1]);
}

export function mergeHighlightSpans(spans: readonly TextHighlightSpan[]): TextHighlightSpan[] {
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

function canSubsequenceMatch(haystack: string, needle: string, hStart: number, nStart: number): boolean {
  let hi = hStart;
  for (let ni = nStart; ni < needle.length; ni += 1) {
    const found = haystack.indexOf(needle[ni], hi);
    if (found < 0) return false;
    hi = found + 1;
  }
  return true;
}

function buildSubsequenceIndices(lower: string, token: string, preferBoundaries: boolean): number[] | null {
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
        if (found === prev + 1 || isWordBoundary(lower, found)) {
          if (canSubsequenceMatch(lower, token, found + 1, ti + 1)) {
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

function scoreSubsequence(lower: string, token: string, indices: readonly number[]): number {
  let score = 55;
  let allBoundaries = true;
  for (let k = 0; k < indices.length; k += 1) {
    const idx = indices[k];
    const prev = k > 0 ? indices[k - 1] : -1;
    const boundary = isWordBoundary(lower, idx);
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

export function fuzzyMatchText(
  text: string,
  rawToken: string
): { score: number; spans: TextHighlightSpan[] } | null {
  const token = rawToken.trim().toLowerCase();
  if (!token) return { score: 0, spans: [] };
  if (!text) return null;

  const lower = text.toLowerCase();
  const lenRatio = token.length / Math.max(1, text.length);

  // Tier 1: Exact match
  if (lower === token) {
    return { score: 200, spans: [[0, text.length]] };
  }

  // Tier 2: Prefix match
  if (lower.startsWith(token)) {
    return { score: 165 + Math.round(lenRatio * 20), spans: [[0, token.length]] };
  }

  // Tier 3: Contiguous substring at a word boundary
  let searchFrom = 0;
  while (searchFrom < lower.length) {
    const idx = lower.indexOf(token, searchFrom);
    if (idx < 0) break;
    if (isWordBoundary(lower, idx)) {
      return {
        score: 140 - Math.min(20, idx) + Math.round(lenRatio * 12),
        spans: [[idx, idx + token.length]],
      };
    }
    searchFrom = idx + 1;
  }

  // Tier 4: Contiguous substring anywhere
  const subIdx = lower.indexOf(token);
  if (subIdx >= 0) {
    return {
      score: 110 - Math.min(20, subIdx) + Math.round(lenRatio * 10),
      spans: [[subIdx, subIdx + token.length]],
    };
  }

  // Tier 5: Ordered subsequence fuzzy match (compare boundary-first vs earliest)
  const candBoundary = buildSubsequenceIndices(lower, token, true);
  const candEarliest = buildSubsequenceIndices(lower, token, false);
  if (!candBoundary && !candEarliest) return null;

  const scoreA = candBoundary ? scoreSubsequence(lower, token, candBoundary) : -1;
  const scoreB = candEarliest ? scoreSubsequence(lower, token, candEarliest) : -1;
  const bestIndices = scoreA >= scoreB ? candBoundary! : candEarliest!;
  const bestScore = Math.max(scoreA, scoreB);

  const rawSpans: TextHighlightSpan[] = bestIndices.map((idx) => [idx, idx + 1] as const);
  return { score: bestScore, spans: mergeHighlightSpans(rawSpans) };
}

function matchSingleTokenAgainstItem(
  item: CelestiaCommandItem,
  token: string
): { score: number; labelSpans: TextHighlightSpan[]; field: "label" | "keyword" | "hint" | "group" } | null {
  const lowerToken = token.toLowerCase();
  const labelHit = fuzzyMatchText(item.label, lowerToken);
  let bestScore = labelHit ? labelHit.score : -1;
  let bestField: "label" | "keyword" | "hint" | "group" = "label";

  if (item.keywords && item.keywords.length > 0) {
    let bestKw = -1;
    for (const kw of item.keywords) {
      if (!kw) continue;
      if (kw.toLowerCase() === lowerToken) {
        bestKw = Math.max(bestKw, 155);
      } else {
        const kwHit = fuzzyMatchText(kw, lowerToken);
        if (kwHit) bestKw = Math.max(bestKw, Math.round(kwHit.score * 0.82));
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

  if (item.hint) {
    const hintHit = fuzzyMatchText(item.hint, lowerToken);
    if (hintHit) {
      const weighted = Math.round(hintHit.score * 0.72);
      if (weighted > bestScore) {
        bestScore = weighted;
        bestField = "hint";
      }
    }
  }

  const groupHit = fuzzyMatchText(item.group, lowerToken);
  if (groupHit) {
    const weighted = Math.round(groupHit.score * 0.62);
    if (weighted > bestScore) {
      bestScore = weighted;
      bestField = "group";
    }
  }

  if (bestScore < 0) return null;
  return {
    score: bestScore,
    labelSpans: labelHit ? labelHit.spans : [],
    field: bestField,
  };
}

export function scoreCelestiaCommand(
  item: CelestiaCommandItem,
  rawQuery: string
): CelestiaCommandMatch | null {
  const q = rawQuery.trim();
  if (!q) {
    return { item, score: 0, matches: [], matchedField: "all" };
  }

  const fullHit = matchSingleTokenAgainstItem(item, q);
  const tokens = q.split(/\s+/).filter(Boolean);

  let multiHit: CelestiaCommandMatch | null = null;
  if (tokens.length > 1) {
    let totalScore = 0;
    let allInLabel = true;
    const collectedSpans: TextHighlightSpan[] = [];
    let failed = false;

    for (const tok of tokens) {
      const hit = matchSingleTokenAgainstItem(item, tok);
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
        matches: mergeHighlightSpans(collectedSpans),
        matchedField: "multi",
      };
    }
  }

  if (!fullHit && !multiHit) return null;

  const fullMatch: CelestiaCommandMatch | null = fullHit
    ? {
        item,
        score: fullHit.score,
        matches: fullHit.labelSpans,
        matchedField: fullHit.field,
      }
    : null;

  if (multiHit && (!fullMatch || multiHit.score >= fullMatch.score)) {
    return multiHit;
  }
  return fullMatch;
}

export function rankCelestiaCommands(
  items: readonly CelestiaCommandItem[],
  query: string
): CelestiaCommandMatch[] {
  if (!query.trim()) {
    return items.map((item) => ({
      item,
      score: 0,
      matches: [],
      matchedField: "all" as const,
    }));
  }

  const ranked: Array<{ match: CelestiaCommandMatch; origIdx: number }> = [];
  for (let i = 0; i < items.length; i += 1) {
    const match = scoreCelestiaCommand(items[i], query);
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

export function createCelestiaCommandRegistry(
  initialItems?: readonly CelestiaCommandItem[]
): CelestiaCommandRegistry {
  const store = new Map<string, CelestiaCommandItem>();

  const register = (item: CelestiaCommandItem): (() => void) => {
    store.set(item.id, item);
    return () => {
      if (store.get(item.id) === item) {
        store.delete(item.id);
      }
    };
  };

  const registerMany = (items: readonly CelestiaCommandItem[]): (() => void) => {
    const unsubs = items.map((item) => register(item));
    return () => {
      for (const unsub of unsubs) unsub();
    };
  };

  if (initialItems && initialItems.length > 0) {
    registerMany(initialItems);
  }

  const list = (): CelestiaCommandItem[] => Array.from(store.values());

  return {
    register,
    registerMany,
    unregister: (id: string) => store.delete(id),
    has: (id: string) => store.has(id),
    get: (id: string) => store.get(id),
    clear: () => store.clear(),
    list,
    search: (query: string) => rankCelestiaCommands(list(), query),
  };
}

export function buildDefaultCelestiaCommands(
  input: CelestiaDefaultCommandsInput,
  handlers: CelestiaCommandActionHandlers
): CelestiaCommandItem[] {
  const close = handlers.closePalette;
  const list: CelestiaCommandItem[] = [];

  // 1. Modules
  for (const m of input.modules) {
    list.push({
      id: `mod:${m.id}`,
      group: "Modules",
      label: m.label,
      hint: `Ctrl+Shift+${m.shortcutDigit}`,
      keywords: [
        ...(CELESTIA_MODULE_KEYWORDS[m.id] || []),
        m.id,
        m.shortLabel,
        m.domainNote || "",
        m.summonAlias || "",
      ].filter(Boolean),
      iconKey: m.id,
      priority: 10,
      onSelect: () => {
        close();
        handlers.setCelestiaTab(m.id);
      },
    });
  }

  // 2. Pantheon Entities (Converse & Inspect)
  for (const e of input.entities) {
    list.push({
      id: `chat:${e.id}`,
      group: "Pantheon Chamber",
      label: `Converse with ${e.name}`,
      hint: e.title,
      entityId: e.id,
      keywords: [
        e.id,
        e.name,
        e.shortName || "",
        e.title,
        "chamber",
        "chat",
        "converse",
        "talk",
        "pantheon",
      ].filter(Boolean),
      priority: 7,
      onSelect: () => {
        close();
        handlers.openChamber(e.id);
      },
    });

    if (e.id !== "heavenly_principles") {
      list.push({
        id: `inspect:${e.id}`,
        group: "Pantheon Dossier",
        label: `Inspect ${e.name}`,
        hint: e.title,
        entityId: e.id,
        keywords: [
          e.id,
          e.name,
          e.shortName || "",
          e.title,
          "inspect",
          "inspector",
          "dossier",
          "shade",
          "details",
        ].filter(Boolean),
        priority: 8,
        onSelect: () => {
          close();
          handlers.inspectShade(e.id);
        },
      });
    }
  }

  // 3. Layout Modes & Docks
  list.push(
    {
      id: "preset:focus",
      group: "Layout & Docks",
      label: "Layout: Focus Mode",
      hint: "Alt+1",
      keywords: ["layout", "preset", "focus", "minimal", "zen"],
      iconKey: "layout",
      priority: 6,
      onSelect: () => {
        close();
        handlers.applyPreset("focus");
      },
    },
    {
      id: "preset:command",
      group: "Layout & Docks",
      label: "Layout: Command Split",
      hint: "Alt+2",
      keywords: ["layout", "preset", "command", "split", "default"],
      iconKey: "split",
      priority: 6,
      onSelect: () => {
        close();
        handlers.applyPreset("command");
      },
    },
    {
      id: "preset:telemetry",
      group: "Layout & Docks",
      label: "Layout: Telemetry Deck",
      hint: "Alt+3",
      keywords: ["layout", "preset", "telemetry", "deck", "compact", "monitor"],
      iconKey: "sliders",
      priority: 6,
      onSelect: () => {
        close();
        handlers.applyPreset("telemetry");
      },
    },
    {
      id: "dock:left",
      group: "Layout & Docks",
      label: "Cycle Left Pantheon Dock",
      hint: "Alt+[",
      keywords: ["left", "dock", "sidebar", "navigator", "pantheon", "toggle"],
      iconKey: "panel-left",
      priority: 6,
      onSelect: () => {
        close();
        handlers.cycleLeftDock();
      },
    },
    {
      id: "dock:right",
      group: "Layout & Docks",
      label: "Toggle Right Inspector Dock",
      hint: "Ctrl+\\ · Alt+]",
      keywords: ["right", "dock", "inspector", "dossier", "panel", "toggle"],
      iconKey: "panel-right",
      priority: 6,
      onSelect: () => {
        close();
        handlers.toggleRightInspector();
      },
    },
    {
      id: "dock:bottom",
      group: "Layout & Docks",
      label: "Toggle Live Telemetry Drawer",
      hint: "Alt+T",
      keywords: ["telemetry", "drawer", "bottom", "operations", "events", "audit", "logs", "toggle"],
      iconKey: "panel-bottom",
      priority: 6,
      onSelect: () => {
        close();
        handlers.toggleBottomDrawer();
      },
    },
    {
      id: "dock:density",
      group: "Layout & Docks",
      label:
        input.density === "compact"
          ? "Switch to Comfortable Density"
          : "Switch to Compact Density",
      keywords: ["density", "compact", "comfortable", "spacing", "layout"],
      iconKey: "sliders",
      priority: 6,
      onSelect: () => {
        close();
        handlers.setDensity(input.density === "compact" ? "comfortable" : "compact");
      },
    },
    {
      id: "dock:reset",
      group: "Layout & Docks",
      label: "Reset Workspace Layout",
      hint: "Alt+0",
      keywords: ["reset", "layout", "default", "restore", "dock"],
      iconKey: "reset",
      priority: 6,
      onSelect: () => {
        close();
        handlers.resetLayout();
      },
    }
  );

  if (input.pinnedSplitKind !== "none") {
    list.push({
      id: "dock:clear-split",
      group: "Layout & Docks",
      label: "Unpin Split-Stage Slot",
      hint: "Alt+P",
      keywords: ["unpin", "split", "stage", "close", "clear"],
      iconKey: "split",
      priority: 6,
      onSelect: () => {
        close();
        handlers.clearSplit();
      },
    });
  }

  // 4. Quick Actions
  list.push(
    {
      id: "act:convene",
      group: "Actions",
      label: "Convene Inter-Shade Conclave / Audience",
      keywords: ["convene", "conclave", "meeting", "audience", "summon", "shades"],
      iconKey: "plus",
      priority: 5,
      onSelect: () => {
        close();
        handlers.openConveneModal();
      },
    },
    {
      id: "act:oversight",
      group: "Actions",
      label: "Open Oversight & Shared Blackboard",
      keywords: ["oversight", "blackboard", "autonomy", "audit", "inspector", "sovereign"],
      iconKey: "shield",
      priority: 5,
      onSelect: () => {
        close();
        handlers.openOversight();
      },
    },
    ...(handlers.openShadeBrowser
      ? [
          {
            id: "act:shade-browser",
            group: "Actions",
            label: "Browse Shade Attributes & Filters",
            keywords: ["browse", "shade", "attribute", "filter", "search", "inspector"],
            iconKey: "search" as const,
            priority: 6,
            onSelect: () => {
              close();
              handlers.openShadeBrowser?.();
            },
          },
        ]
      : []),
    {
      id: "act:run-audit",
      group: "Actions",
      label: "Run Sovereign Oversight Audit Now",
      keywords: ["audit", "oversight", "run", "sovereign", "verify", "check"],
      iconKey: "scale",
      priority: 5,
      onSelect: () => {
        close();
        handlers.runOversightAudit();
      },
    },
    {
      id: "act:run-ouro",
      group: "Actions",
      label: "Run Ouroboros 4-Phase Metabolism Cycle",
      keywords: ["ouroboros", "metabolism", "cycle", "run", "heal", "evolve"],
      iconKey: "ouroboros",
      priority: 5,
      onSelect: () => {
        close();
        handlers.runOuroborosCycle();
      },
    },
    {
      id: "act:admin",
      group: "Actions",
      label: input.adminMode ? "Disable Admin Overrides Mode" : "Enable Admin Overrides Mode",
      keywords: ["admin", "overrides", "mode", "tribunal", "toggle"],
      iconKey: "sliders",
      priority: 5,
      onSelect: () => {
        close();
        handlers.setAdminMode(!input.adminMode);
      },
    }
  );

  if (handlers.openGlobalPalette) {
    const openGlobal = handlers.openGlobalPalette;
    list.push({
      id: "act:global-palette",
      group: "Actions",
      label: "Open Global Workbench Command Palette",
      hint: "Ctrl+Shift+K",
      keywords: ["global", "workbench", "threads", "models", "themes", "palette"],
      iconKey: "search",
      priority: 3,
      onSelect: () => {
        close();
        openGlobal();
      },
    });
  }

  // 5. Recent Operations
  for (const r of (input.recentRuns || []).slice(0, 8)) {
    list.push({
      id: `run:${r.runId}`,
      group: "Recent Operations",
      label: `${r.label} (${r.phase})`,
      hint: r.statusDetail,
      keywords: ["operation", "run", "recent", r.phase, r.label].filter(Boolean),
      iconKey: "activity",
      priority: 2,
      onSelect: () => {
        close();
        handlers.toggleBottomDrawer("operations");
      },
    });
  }

  return list;
}

export function resolveCelestiaShortcutAction(
  e: CelestiaShortcutEventLike,
  ctx: CelestiaShortcutContext
): CelestiaShortcutAction | null {
  const mod = Boolean(e.ctrlKey || e.metaKey);
  const alt = Boolean(e.altKey);
  const shift = Boolean(e.shiftKey);
  const code = e.code || "";
  const keyLower = (e.key || "").toLowerCase();

  // 1. Escape: layered dismiss (works even inside inputs)
  if (e.key === "Escape") {
    if (ctx.quickPaletteOpen) return { type: "close_quick_palette" };
    if (ctx.hasActiveModal) return { type: "close_modal" };
    if (ctx.hasMobileDrawer) return { type: "close_mobile_drawers" };
    if (ctx.bottomDrawerOpen) return { type: "close_bottom_drawer" };
    if (ctx.editable && ctx.inCelestiaDeck) return { type: "blur_editable" };
    return null;
  }

  // 2. Cmd/Ctrl+K or Alt+K: Celestia Quick-Switch Palette (allowed even inside inputs)
  const isKeyK = code === "KeyK" || keyLower === "k";
  if (isKeyK && mod && !alt && !shift) {
    return { type: "toggle_quick_palette" };
  }
  if (isKeyK && alt && !mod && !shift) {
    return { type: "toggle_quick_palette" };
  }

  // Guard all remaining shortcuts while typing in editable controls
  if (ctx.editable) return null;

  // 3. Ctrl/Cmd+Shift+1..8: Jump directly to Celestia module
  if (mod && shift && !alt && CELESTIA_MODULE_BY_DIGIT[code]) {
    return { type: "switch_tab", tab: CELESTIA_MODULE_BY_DIGIT[code] };
  }

  // 4. Alt-prefixed layout & workspace controls (explicitly skip native host Alt+Space, Alt+S)
  if (alt && !mod && !shift) {
    if (code === "Digit1") return { type: "apply_preset", preset: "focus" };
    if (code === "Digit2") return { type: "apply_preset", preset: "command" };
    if (code === "Digit3") return { type: "apply_preset", preset: "telemetry" };
    if (code === "Digit0") return { type: "reset_layout" };
    if (code === "BracketLeft") return { type: "cycle_left_dock" };
    if (code === "BracketRight") return { type: "toggle_right_inspector" };
    if (code === "KeyT") return { type: "toggle_bottom_drawer" };
    if (code === "KeyC") return { type: "open_chamber" };
    if (code === "KeyP") return { type: "toggle_split" };
  }

  return null;
}
