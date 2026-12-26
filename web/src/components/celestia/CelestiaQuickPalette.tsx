import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Activity,
  Columns2,
  Crown,
  Dna,
  Eye,
  GitFork,
  Infinity as InfinityIcon,
  LayoutGrid,
  MessageSquare,
  PanelBottom,
  PanelLeft,
  PanelRight,
  Plus,
  RotateCcw,
  Scale,
  Search,
  Shield,
  SlidersHorizontal,
  Swords,
} from "lucide-react";
import { useWorkbenchStore } from "../../store";
import { EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import {
  buildDefaultCelestiaCommands,
  createCelestiaCommandRegistry,
  type CelestiaCommandIconKey,
  type CelestiaCommandMatch,
  type TextHighlightSpan,
} from "./celestiaCommandRegistry";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { CELESTIA_MODULES, CELESTIA_PANTHEON_IDS } from "./types";

const ICON_MAP: Record<CelestiaCommandIconKey, typeof Crown> = {
  throne: Crown,
  conclaves: MessageSquare,
  parliament: Scale,
  tot: GitFork,
  foresight: Eye,
  evolver: Dna,
  arena: Swords,
  ouroboros: InfinityIcon,
  layout: LayoutGrid,
  split: Columns2,
  sliders: SlidersHorizontal,
  "panel-left": PanelLeft,
  "panel-right": PanelRight,
  "panel-bottom": PanelBottom,
  reset: RotateCcw,
  plus: Plus,
  shield: Shield,
  scale: Scale,
  activity: Activity,
  search: Search,
};

function renderHighlightedLabel(label: string, spans: readonly TextHighlightSpan[]): ReactNode {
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
          className="rounded-[2px] px-[1px] font-semibold"
          style={{
            backgroundColor: "var(--cel-cyan-soft)",
            color: "var(--cel-cyan)",
          }}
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

export function CelestiaQuickPalette() {
  const open = useCelestiaLayoutStore((s) => s.quickPaletteOpen);
  const setOpen = useCelestiaLayoutStore((s) => s.setQuickPaletteOpen);
  const adminMode = useCelestiaLayoutStore((s) => s.adminMode);
  const density = useCelestiaLayoutStore((s) => s.density);
  const pinnedSplit = useCelestiaLayoutStore((s) => s.pinnedSplit);
  const applyPreset = useCelestiaLayoutStore((s) => s.applyPreset);
  const resetLayout = useCelestiaLayoutStore((s) => s.resetLayout);
  const cycleLeftDock = useCelestiaLayoutStore((s) => s.cycleLeftDock);
  const toggleRightInspector = useCelestiaLayoutStore((s) => s.toggleRightInspector);
  const toggleBottomDrawer = useCelestiaLayoutStore((s) => s.toggleBottomDrawer);
  const setDensity = useCelestiaLayoutStore((s) => s.setDensity);
  const clearSplit = useCelestiaLayoutStore((s) => s.clearSplit);
  const setAdminMode = useCelestiaLayoutStore((s) => s.setAdminMode);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const openShadeBrowser = useCelestiaLayoutStore((s) => s.openShadeBrowser);
  const openChamberFor = useCelestiaLayoutStore((s) => s.openChamberFor);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);
  const setActiveModal = useCelestiaLayoutStore((s) => s.setActiveModal);

  const setCelestiaTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const openChamberSession = useWorkbenchStore((s) => s.openChamberSession);
  const startOversightAudit = useWorkbenchStore((s) => s.startOversightAudit);
  const startOuroborosCycle = useWorkbenchStore((s) => s.startOuroborosCycle);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);

  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const itemRefs = useRef<Map<string, HTMLButtonElement | null>>(new Map());

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIdx(0);
    window.setTimeout(() => inputRef.current?.focus(), 10);
  }, [open]);

  const registry = useMemo(() => {
    const entities = CELESTIA_PANTHEON_IDS.map((id) => {
      const v = resolveEntityVisual(id);
      return { id, name: v.name, shortName: v.shortName, title: v.title };
    });
    const recentRuns = (celestiaRunOrder || [])
      .slice(0, 8)
      .map((rid) => celestiaRuns?.[rid])
      .filter((r): r is NonNullable<typeof r> => Boolean(r));

    const commands = buildDefaultCelestiaCommands(
      {
        modules: CELESTIA_MODULES,
        entities,
        adminMode,
        density,
        pinnedSplitKind: pinnedSplit.kind,
        recentRuns,
      },
      {
        closePalette: () => setOpen(false),
        setCelestiaTab,
        openChamber: (entityId) => {
          openChamberSession?.(entityId);
          openChamberFor(entityId, "inspector");
        },
        inspectShade: (shadeId) => selectShade(shadeId, true),
        applyPreset,
        cycleLeftDock,
        toggleRightInspector,
        toggleBottomDrawer,
        setDensity,
        resetLayout,
        clearSplit,
        openConveneModal: () => {
          setCelestiaTab("conclaves");
          setActiveModal({ kind: "convene" });
        },
        openOversight: () => setRightInspectorTab("oversight", true),
        openShadeBrowser,
        runOversightAudit: () => {
          setRightInspectorTab("oversight", true);
          void startOversightAudit?.();
        },
        runOuroborosCycle: () => {
          setCelestiaTab("ouroboros");
          void startOuroborosCycle?.();
        },
        setAdminMode,
        openGlobalPalette: () => useWorkbenchStore.getState().setCommandPaletteOpen(true),
      }
    );

    return createCelestiaCommandRegistry(commands);
  }, [
    adminMode,
    applyPreset,
    celestiaRunOrder,
    celestiaRuns,
    clearSplit,
    cycleLeftDock,
    density,
    openChamberFor,
    openChamberSession,
    openShadeBrowser,
    pinnedSplit.kind,
    resetLayout,
    selectShade,
    setActiveModal,
    setAdminMode,
    setCelestiaTab,
    setDensity,
    setOpen,
    setRightInspectorTab,
    startOuroborosCycle,
    startOversightAudit,
    toggleBottomDrawer,
    toggleRightInspector,
  ]);

  const matches = useMemo(() => registry.search(query), [registry, query]);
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
    const el = itemRefs.current.get(activeMatch.item.id);
    el?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeMatch]);

  if (!open) return null;

  const grouped = new Map<string, Array<{ entry: CelestiaCommandMatch; idx: number }>>();
  if (!isSearching) {
    matches.forEach((entry, idx) => {
      const arr = grouped.get(entry.item.group) || [];
      arr.push({ entry, idx });
      grouped.set(entry.item.group, arr);
    });
  }

  const renderOption = (entry: CelestiaCommandMatch, idx: number, showGroupBadge: boolean) => {
    const { item, matches: spans } = entry;
    const Icon = item.iconKey ? ICON_MAP[item.iconKey] : undefined;
    const active = idx === activeIdx;
    return (
      <button
        key={item.id}
        id={`cel-pal-opt-${item.id}`}
        ref={(el) => {
          if (el) itemRefs.current.set(item.id, el);
          else itemRefs.current.delete(item.id);
        }}
        type="button"
        role="option"
        aria-selected={active}
        onMouseEnter={() => setActiveIdx(idx)}
        onClick={item.onSelect}
        className="w-full px-2.5 py-1.5 rounded-[var(--cel-r-control)] flex items-center justify-between gap-2 text-left text-[12px] transition"
        style={{
          backgroundColor: active ? "var(--cel-active)" : "transparent",
          color: active ? "var(--cel-text-1)" : "var(--cel-text-2)",
        }}
      >
        <span className="inline-flex items-center gap-2 min-w-0">
          {item.entityId ? (
            <EntitySigil entityId={item.entityId} size={14} className="shrink-0" />
          ) : Icon ? (
            <Icon
              className="w-3.5 h-3.5 shrink-0"
              style={{ color: active ? "var(--cel-cyan)" : "var(--cel-text-3)" }}
            />
          ) : null}
          <span className="truncate font-medium">{renderHighlightedLabel(item.label, spans)}</span>
        </span>
        <span className="inline-flex items-center gap-1.5 shrink-0">
          {showGroupBadge && (
            <span
              className="font-mono text-[9.5px] uppercase tracking-[0.05em] px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border whitespace-nowrap"
              style={{
                backgroundColor: "var(--cel-elevated)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-3)",
              }}
            >
              {item.group}
            </span>
          )}
          {item.hint && (
            <span
              className="font-mono text-[10px] truncate max-w-[160px] shrink-0"
              style={{ color: "var(--cel-text-3)" }}
            >
              {item.hint}
            </span>
          )}
        </span>
      </button>
    );
  };

  return (
    <div
      className="fixed inset-0 z-50 bg-black/55 backdrop-blur-[2px] flex items-start justify-center pt-[11vh] px-4"
      role="dialog"
      aria-modal="true"
      aria-label="Celestia Quick Switch Palette"
      onClick={() => setOpen(false)}
    >
      <div
        className="cel-glass-overlay w-full max-w-lg overflow-hidden flex flex-col max-h-[68vh]"
        onClick={(e) => e.stopPropagation()}
      >
        <div
          className="px-3.5 py-2.5 flex items-center gap-2.5"
          style={{ borderBottom: "1px solid var(--cel-hairline)" }}
        >
          <Search className="w-4 h-4 shrink-0" style={{ color: "var(--cel-cyan)" }} />
          <input
            ref={inputRef}
            role="combobox"
            aria-expanded={open}
            aria-controls="celestia-quick-palette-list"
            aria-autocomplete="list"
            aria-activedescendant={activeMatch ? `cel-pal-opt-${activeMatch.item.id}` : undefined}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                e.stopPropagation();
                setOpen(false);
              } else if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIdx((i) => (matches.length ? (i + 1) % matches.length : 0));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIdx((i) => (matches.length ? (i - 1 + matches.length) % matches.length : 0));
              } else if (e.key === "Home") {
                e.preventDefault();
                setActiveIdx(0);
              } else if (e.key === "End") {
                e.preventDefault();
                setActiveIdx(Math.max(0, matches.length - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                matches[activeIdx]?.item.onSelect();
              }
            }}
            placeholder="Jump to Celestia module, Shade, Chamber, layout preset, or run..."
            className="flex-1 bg-transparent text-[13px] outline-none"
            style={{ color: "var(--cel-text-1)" }}
          />
          <kbd
            className="font-mono text-[10px] px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border"
            style={{
              backgroundColor: "var(--cel-elevated)",
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-3)",
            }}
          >
            Esc
          </kbd>
        </div>

        <div
          id="celestia-quick-palette-list"
          role="listbox"
          aria-label="Celestia commands"
          className="flex-1 overflow-y-auto p-2 space-y-2"
        >
          {matches.length === 0 ? (
            <div className="py-8 text-center text-[12px]" style={{ color: "var(--cel-text-3)" }}>
              No matching Celestia commands.
            </div>
          ) : isSearching ? (
            <div className="space-y-0.5">
              {matches.map((entry, idx) => renderOption(entry, idx, true))}
            </div>
          ) : (
            Array.from(grouped.entries()).map(([groupName, entries]) => (
              <div key={groupName} className="space-y-0.5">
                <div
                  className="px-2 py-1 font-mono text-[10px] uppercase tracking-[0.09em]"
                  style={{ color: "var(--cel-text-3)" }}
                >
                  {groupName}
                </div>
                {entries.map(({ entry, idx }) => renderOption(entry, idx, false))}
              </div>
            ))
          )}
        </div>

        <div
          className="h-7 px-3 flex items-center justify-between gap-2 font-mono text-[10px] shrink-0 select-none"
          style={{
            backgroundColor: "var(--cel-surface)",
            borderTop: "1px solid var(--cel-hairline)",
            color: "var(--cel-text-3)",
          }}
        >
          <span>↑↓ Navigate · ↵ Run · Esc Close</span>
          <span>Ctrl+Shift+K Global Palette</span>
        </div>
      </div>
    </div>
  );
}
