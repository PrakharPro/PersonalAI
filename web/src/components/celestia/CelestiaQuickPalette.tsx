import { useEffect, useMemo, useRef, useState } from "react";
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
import type { CelestiaTab } from "../../types";
import { EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { CELESTIA_MODULES, CELESTIA_PANTHEON_IDS } from "./types";

interface QuickItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  entityId?: string;
  icon?: typeof Crown;
  onSelect: () => void;
}

const MOD_ICONS: Record<CelestiaTab, typeof Crown> = {
  throne: Crown,
  conclaves: MessageSquare,
  parliament: Scale,
  tot: GitFork,
  foresight: Eye,
  evolver: Dna,
  arena: Swords,
  ouroboros: InfinityIcon,
};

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

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIdx(0);
    window.setTimeout(() => inputRef.current?.focus(), 10);
  }, [open]);

  const items = useMemo<QuickItem[]>(() => {
    const close = () => setOpen(false);
    const list: QuickItem[] = [];

    // 1. Modules
    for (const m of CELESTIA_MODULES) {
      list.push({
        id: `mod:${m.id}`,
        group: "Modules",
        label: m.label,
        hint: `Ctrl+Shift+${m.shortcutDigit}`,
        icon: MOD_ICONS[m.id],
        onSelect: () => {
          close();
          setCelestiaTab(m.id);
        },
      });
    }

    // 2. Pantheon Entities (Converse & Inspect)
    for (const eid of CELESTIA_PANTHEON_IDS) {
      const meta = resolveEntityVisual(eid);
      list.push({
        id: `chat:${eid}`,
        group: "Pantheon Chamber",
        label: `Converse with ${meta.name}`,
        hint: meta.title,
        entityId: eid,
        onSelect: () => {
          close();
          openChamberSession?.(eid);
          openChamberFor(eid, "inspector");
        },
      });
      if (eid !== "heavenly_principles") {
        list.push({
          id: `inspect:${eid}`,
          group: "Pantheon Dossier",
          label: `Inspect ${meta.name}`,
          hint: meta.title,
          entityId: eid,
          onSelect: () => {
            close();
            selectShade(eid, true);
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
        icon: LayoutGrid,
        onSelect: () => {
          close();
          applyPreset("focus");
        },
      },
      {
        id: "preset:command",
        group: "Layout & Docks",
        label: "Layout: Command Split",
        hint: "Alt+2",
        icon: Columns2,
        onSelect: () => {
          close();
          applyPreset("command");
        },
      },
      {
        id: "preset:telemetry",
        group: "Layout & Docks",
        label: "Layout: Telemetry Deck",
        hint: "Alt+3",
        icon: SlidersHorizontal,
        onSelect: () => {
          close();
          applyPreset("telemetry");
        },
      },
      {
        id: "dock:left",
        group: "Layout & Docks",
        label: "Cycle Left Pantheon Dock",
        hint: "Alt+[",
        icon: PanelLeft,
        onSelect: () => {
          close();
          cycleLeftDock();
        },
      },
      {
        id: "dock:right",
        group: "Layout & Docks",
        label: "Toggle Right Inspector Dock",
        hint: "Ctrl+\\ · Alt+]",
        icon: PanelRight,
        onSelect: () => {
          close();
          toggleRightInspector();
        },
      },
      {
        id: "dock:bottom",
        group: "Layout & Docks",
        label: "Toggle Live Telemetry Drawer",
        hint: "Alt+T",
        icon: PanelBottom,
        onSelect: () => {
          close();
          toggleBottomDrawer();
        },
      },
      {
        id: "dock:density",
        group: "Layout & Docks",
        label: density === "compact" ? "Switch to Comfortable Density" : "Switch to Compact Density",
        icon: SlidersHorizontal,
        onSelect: () => {
          close();
          setDensity(density === "compact" ? "comfortable" : "compact");
        },
      },
      {
        id: "dock:reset",
        group: "Layout & Docks",
        label: "Reset Workspace Layout",
        hint: "Alt+0",
        icon: RotateCcw,
        onSelect: () => {
          close();
          resetLayout();
        },
      }
    );

    if (pinnedSplit.kind !== "none") {
      list.push({
        id: "dock:clear-split",
        group: "Layout & Docks",
        label: "Unpin Split-Stage Slot",
        hint: "Alt+P",
        icon: Columns2,
        onSelect: () => {
          close();
          clearSplit();
        },
      });
    }

    // 4. Quick Actions
    list.push(
      {
        id: "act:convene",
        group: "Actions",
        label: "Convene Inter-Shade Conclave / Audience",
        icon: Plus,
        onSelect: () => {
          close();
          setCelestiaTab("conclaves");
          setActiveModal({ kind: "convene" });
        },
      },
      {
        id: "act:oversight",
        group: "Actions",
        label: "Open Oversight & Shared Blackboard",
        icon: Shield,
        onSelect: () => {
          close();
          setRightInspectorTab("oversight", true);
        },
      },
      {
        id: "act:run-audit",
        group: "Actions",
        label: "Run Sovereign Oversight Audit Now",
        icon: Scale,
        onSelect: () => {
          close();
          setRightInspectorTab("oversight", true);
          void startOversightAudit?.();
        },
      },
      {
        id: "act:run-ouro",
        group: "Actions",
        label: "Run Ouroboros 4-Phase Metabolism Cycle",
        icon: InfinityIcon,
        onSelect: () => {
          close();
          setCelestiaTab("ouroboros");
          void startOuroborosCycle?.();
        },
      },
      {
        id: "act:admin",
        group: "Actions",
        label: adminMode ? "Disable Admin Overrides Mode" : "Enable Admin Overrides Mode",
        icon: SlidersHorizontal,
        onSelect: () => {
          close();
          setAdminMode(!adminMode);
        },
      }
    );

    // 5. Recent Runs
    for (const rid of (celestiaRunOrder || []).slice(0, 8)) {
      const r = celestiaRuns?.[rid];
      if (!r) continue;
      list.push({
        id: `run:${r.runId}`,
        group: "Recent Operations",
        label: `${r.label} (${r.phase})`,
        hint: r.statusDetail,
        icon: Activity,
        onSelect: () => {
          close();
          toggleBottomDrawer("operations");
        },
      });
    }

    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (i) =>
        i.label.toLowerCase().includes(q) ||
        (i.hint || "").toLowerCase().includes(q) ||
        i.group.toLowerCase().includes(q)
    );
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
    pinnedSplit.kind,
    query,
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

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  if (!open) return null;

  const grouped = new Map<string, Array<{ item: QuickItem; idx: number }>>();
  items.forEach((item, idx) => {
    const arr = grouped.get(item.group) || [];
    arr.push({ item, idx });
    grouped.set(item.group, arr);
  });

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
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                setOpen(false);
              } else if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIdx((i) => (items.length ? (i + 1) % items.length : 0));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIdx((i) => (items.length ? (i - 1 + items.length) % items.length : 0));
              } else if (e.key === "Enter") {
                e.preventDefault();
                items[activeIdx]?.onSelect();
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

        <div className="flex-1 overflow-y-auto p-2 space-y-2">
          {items.length === 0 ? (
            <div className="py-8 text-center text-[12px]" style={{ color: "var(--cel-text-3)" }}>
              No matching Celestia commands.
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
                {entries.map(({ item, idx }) => {
                  const Icon = item.icon;
                  const active = idx === activeIdx;
                  return (
                    <button
                      key={item.id}
                      type="button"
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
                        <span className="truncate font-medium">{item.label}</span>
                      </span>
                      {item.hint && (
                        <span
                          className="font-mono text-[10px] truncate max-w-[160px] shrink-0"
                          style={{ color: "var(--cel-text-3)" }}
                        >
                          {item.hint}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
