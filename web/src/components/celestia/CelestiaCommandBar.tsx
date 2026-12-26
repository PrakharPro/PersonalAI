import { useMemo } from "react";
import {
  Activity,
  Crown,
  Dna,
  Eye,
  GitFork,
  Infinity as InfinityIcon,
  Menu,
  MessageSquare,
  PanelBottom,
  PanelLeft,
  PanelRight,
  RotateCcw,
  Scale,
  Search,
  Send,
  Swords,
  WifiOff,
} from "lucide-react";
import { useWorkbenchStore } from "../../store";
import type { CelestiaRunKind, CelestiaRunPhase, CelestiaTab } from "../../types";
import { EntitySigil, resolveEntityVisual } from "../EntityVisuals";
import { OrbitalBeacon } from "./CelestiaPrimitives";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { CELESTIA_MODULES, type CelestiaLayoutPreset } from "./types";

const MODULE_ICONS: Record<CelestiaTab, typeof Crown> = {
  throne: Crown,
  conclaves: MessageSquare,
  parliament: Scale,
  tot: GitFork,
  foresight: Eye,
  evolver: Dna,
  arena: Swords,
  ouroboros: InfinityIcon,
};

const TERMINAL_PHASES = new Set<CelestiaRunPhase>(["completed", "cancelled", "errored", "timed_out"]);

function runKindToTab(kind: CelestiaRunKind): CelestiaTab {
  switch (kind) {
    case "chamber":
    case "decree":
    case "oversight":
    case "pulse":
    case "trial":
      return "throne";
    case "conclave":
    case "audience":
    case "conclave_action":
      return "conclaves";
    case "tot":
      return "tot";
    case "arena":
      return "arena";
    case "evolver":
      return "evolver";
    case "ouroboros":
    case "immune":
    case "sentinel":
      return "ouroboros";
    default:
      return "throne";
  }
}

export function CelestiaCommandBar() {
  const tab = useWorkbenchStore((s) => s.celestiaTab);
  const setTab = useWorkbenchStore((s) => s.setCelestiaTab);
  const injectComposerPrompt = useWorkbenchStore((s) => s.injectComposerPrompt);
  const autonomyStatus = useWorkbenchStore((s) => s.autonomyStatus);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const celestiaRuns = useWorkbenchStore((s) => s.celestiaRuns);
  const celestiaRunOrder = useWorkbenchStore((s) => s.celestiaRunOrder);
  const eventsWsConnected = useWorkbenchStore((s) => s.eventsWsConnected);

  const preset = useCelestiaLayoutStore((s) => s.preset);
  const leftDockOpen = useCelestiaLayoutStore((s) => s.leftDockOpen);
  const rightInspectorOpen = useCelestiaLayoutStore((s) => s.rightInspectorOpen);
  const bottomDrawerOpen = useCelestiaLayoutStore((s) => s.bottomDrawerOpen);
  const applyPreset = useCelestiaLayoutStore((s) => s.applyPreset);
  const resetLayout = useCelestiaLayoutStore((s) => s.resetLayout);
  const cycleLeftDock = useCelestiaLayoutStore((s) => s.cycleLeftDock);
  const toggleRightInspector = useCelestiaLayoutStore((s) => s.toggleRightInspector);
  const toggleBottomDrawer = useCelestiaLayoutStore((s) => s.toggleBottomDrawer);
  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);
  const setQuickPaletteOpen = useCelestiaLayoutStore((s) => s.setQuickPaletteOpen);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const setMobileLeftDrawerOpen = useCelestiaLayoutStore((s) => s.setMobileLeftDrawerOpen);
  const setMobileRightDrawerOpen = useCelestiaLayoutStore((s) => s.setMobileRightDrawerOpen);

  const autonomy = autonomyStatus ?? shadesStatus?.autonomy ?? null;
  const autonomyEnabled = autonomy?.enabled ?? true;
  const alertCount =
    (autonomy?.unaudited_actions ?? 0) +
    (autonomy?.pending_hp_accords ?? 0) +
    (autonomy?.last_oversight?.findings_count ?? 0) +
    (shadesStatus?.parliament?.pending_throne_bills_count ?? 0) +
    (shadesStatus?.parliament?.open_complaints_count ?? 0);

  const { activeCount, erroredCount, activeTabs } = useMemo(() => {
    let active = 0;
    let errored = 0;
    const tabsSet = new Set<CelestiaTab>();
    for (const id of celestiaRunOrder || []) {
      const r = celestiaRuns?.[id];
      if (!r) continue;
      if (!TERMINAL_PHASES.has(r.phase)) {
        active += 1;
        tabsSet.add(runKindToTab(r.kind));
      } else if (r.phase === "errored" || r.phase === "timed_out") {
        errored += 1;
      }
    }
    return { activeCount: active, erroredCount: errored, activeTabs: tabsSet };
  }, [celestiaRuns, celestiaRunOrder]);

  const activeModMeta = CELESTIA_MODULES.find((m) => m.id === tab);
  const rulingMeta = activeModMeta?.rulingEntityId
    ? resolveEntityVisual(activeModMeta.rulingEntityId)
    : null;

  const presets: Array<{ id: CelestiaLayoutPreset; label: string; hint: string }> = [
    { id: "focus", label: "Focus", hint: "Focus Mode (Alt+1)" },
    { id: "command", label: "Split", hint: "Command Split (Alt+2)" },
    { id: "telemetry", label: "Deck", hint: "Telemetry Deck (Alt+3)" },
  ];

  const isMac =
    typeof navigator !== "undefined" &&
    /Mac|iPod|iPhone|iPad/i.test(navigator.platform || navigator.userAgent);
  const paletteKeyLabel = isMac ? "⌘K" : "Ctrl+K";

  const handleToggleLeft = () => {
    if (typeof window !== "undefined" && window.innerWidth < 1024) {
      setMobileLeftDrawerOpen(true);
    } else {
      cycleLeftDock();
    }
  };

  const handleToggleRight = () => {
    if (typeof window !== "undefined" && window.innerWidth < 1024) {
      setMobileRightDrawerOpen(true);
    } else {
      toggleRightInspector();
    }
  };

  return (
    <header
      data-celestia-region="command-bar"
      className="shrink-0 select-none z-20"
      style={{ borderBottom: "1px solid var(--cel-hairline)" }}
    >
      {/* Tier 1: Utility & Telemetry Bar (36px, fits <= 754px) */}
      <div
        className="h-9 px-3 flex items-center justify-between gap-3"
        style={{
          backgroundColor: "var(--cel-surface)",
          borderBottom: "1px solid var(--cel-hairline)",
        }}
      >
        {/* Left Telemetry Cluster */}
        <div className="flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={() => setMobileLeftDrawerOpen(true)}
            aria-label="Open Celestia navigator"
            className="lg:hidden p-1 rounded-[var(--cel-r-control)] transition hover:bg-[var(--cel-hover)] shrink-0"
            style={{ color: "var(--cel-text-2)" }}
          >
            <Menu className="w-3.5 h-3.5" />
          </button>

          <div className="flex items-center gap-1.5 min-w-0 whitespace-nowrap">
            <Crown className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--cel-gold)" }} />
            <h2
              className="text-[13px] font-semibold tracking-[-0.015em] truncate"
              style={{ color: "var(--cel-text-1)" }}
            >
              Celestia Neural Cockpit
            </h2>
          </div>

          <button
            type="button"
            onClick={() => setRightInspectorTab("oversight", true)}
            title="Open Autonomy, Oversight & Shared Blackboard"
            className="hidden sm:inline-flex items-center gap-1.5 h-6 px-2 rounded-[var(--cel-r-chip)] border font-mono text-[10px] tracking-[0.06em] uppercase transition hover:brightness-110 whitespace-nowrap"
            style={{
              backgroundColor: autonomyEnabled
                ? "var(--cel-state-autonomy-soft)"
                : "var(--cel-state-idle-soft)",
              borderColor: autonomyEnabled
                ? "var(--cel-state-autonomy-line)"
                : "var(--cel-state-idle-line)",
              color: autonomyEnabled ? "var(--cel-state-autonomy)" : "var(--cel-state-idle)",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${autonomyEnabled ? "animate-pulse" : ""}`}
              style={{
                backgroundColor: autonomyEnabled
                  ? "var(--cel-state-autonomy)"
                  : "var(--cel-state-idle)",
              }}
            />
            <span>AUTO: {autonomyEnabled ? "LIVE" : "PAUSED"}</span>
            {alertCount > 0 && (
              <span
                className="px-1 rounded text-[9.5px] font-semibold"
                style={{
                  backgroundColor: "var(--cel-state-warn-soft)",
                  color: "var(--cel-state-warn)",
                }}
              >
                {alertCount}
              </span>
            )}
          </button>

          {(activeCount > 0 || erroredCount > 0) && (
            <button
              type="button"
              onClick={() => toggleBottomDrawer("operations")}
              title="Inspect live & recent Celestia operations (Alt+T)"
              className="inline-flex items-center gap-1.5 h-6 px-2 rounded-[var(--cel-r-chip)] border font-mono text-[10px] tracking-[0.06em] uppercase transition hover:brightness-110 whitespace-nowrap"
              style={{
                backgroundColor:
                  activeCount > 0 ? "var(--cel-cyan-soft)" : "var(--cel-state-err-soft)",
                borderColor:
                  activeCount > 0 ? "var(--cel-cyan-line)" : "var(--cel-state-err-line)",
                color: activeCount > 0 ? "var(--cel-cyan)" : "var(--cel-state-err)",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {activeCount > 0 ? (
                <OrbitalBeacon size={14} tone="cyan" />
              ) : (
                <Activity className="w-3 h-3" />
              )}
              <span>{activeCount > 0 ? `${activeCount} LIVE` : `${erroredCount} ERR`}</span>
            </button>
          )}

          {eventsWsConnected === false && (
            <span
              title="Events WebSocket reconnecting — silent fallback polling active"
              className="hidden md:inline-flex items-center gap-1 h-6 px-1.5 rounded-[var(--cel-r-chip)] border font-mono text-[10px] uppercase whitespace-nowrap"
              style={{
                backgroundColor: "var(--cel-state-warn-soft)",
                borderColor: "var(--cel-state-warn-line)",
                color: "var(--cel-state-warn)",
              }}
            >
              <WifiOff className="w-3 h-3" />
              POLL
            </span>
          )}
        </div>

        {/* Right Layout & Palette Controls */}
        <div className="flex items-center gap-1.5 shrink-0">
          {/* 3-Mode Preset Switcher (desktop >= 1024px only; <1024px uses slide-over drawers) */}
          <div
            role="group"
            aria-label="Celestia layout presets"
            className="hidden lg:inline-flex items-center p-0.5 rounded-[var(--cel-r-control)] border"
            style={{
              backgroundColor: "var(--cel-deck)",
              borderColor: "var(--cel-hairline)",
            }}
          >
            {presets.map((p) => {
              const active = preset === p.id;
              return (
                <button
                  key={p.id}
                  type="button"
                  title={p.hint}
                  aria-pressed={active}
                  onClick={() => applyPreset(p.id)}
                  className="px-2 py-0.5 rounded-[4px] text-[11px] font-medium transition whitespace-nowrap"
                  style={{
                    backgroundColor: active ? "var(--cel-elevated)" : "transparent",
                    color: active ? "var(--cel-text-1)" : "var(--cel-text-3)",
                    boxShadow: active ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
                  }}
                >
                  {p.label}
                </button>
              );
            })}
          </div>

          {/* Dock Toggles */}
          <div className="inline-flex items-center gap-0.5">
            <button
              type="button"
              onClick={handleToggleLeft}
              title="Cycle Left Pantheon Dock (Alt+[)"
              aria-label="Toggle Left Pantheon Dock"
              aria-pressed={leftDockOpen}
              className="hidden lg:inline-flex w-6 h-6 rounded-[var(--cel-r-control)] items-center justify-center transition"
              style={{
                backgroundColor: leftDockOpen ? "var(--cel-active)" : "transparent",
                color: leftDockOpen ? "var(--cel-text-1)" : "var(--cel-text-3)",
              }}
            >
              <PanelLeft className="w-3.5 h-3.5" />
            </button>

            <button
              type="button"
              onClick={handleToggleRight}
              title="Toggle Right Inspector (Ctrl+\ or Alt+])"
              aria-label="Toggle Right Inspector"
              aria-pressed={rightInspectorOpen}
              className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition"
              style={{
                backgroundColor: rightInspectorOpen ? "var(--cel-active)" : "transparent",
                color: rightInspectorOpen ? "var(--cel-text-1)" : "var(--cel-text-3)",
              }}
            >
              <PanelRight className="w-3.5 h-3.5" />
            </button>

            <button
              type="button"
              onClick={() => toggleBottomDrawer()}
              title="Toggle Live Telemetry Drawer (Alt+T)"
              aria-label="Toggle Bottom Telemetry Drawer"
              aria-pressed={bottomDrawerOpen}
              className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition"
              style={{
                backgroundColor: bottomDrawerOpen ? "var(--cel-active)" : "transparent",
                color: bottomDrawerOpen ? "var(--cel-text-1)" : "var(--cel-text-3)",
              }}
            >
              <PanelBottom className="w-3.5 h-3.5" />
            </button>

            <button
              type="button"
              onClick={resetLayout}
              title="Reset Workspace Layout (Alt+0)"
              aria-label="Reset Workspace Layout"
              className="hidden lg:inline-flex w-6 h-6 rounded-[var(--cel-r-control)] items-center justify-center transition hover:bg-[var(--cel-hover)]"
              style={{ color: "var(--cel-text-3)" }}
            >
              <RotateCcw className="w-3 h-3" />
            </button>
          </div>

          {/* Quick-Switch Palette Trigger */}
          <button
            type="button"
            onClick={() => setQuickPaletteOpen(true)}
            title={`Celestia Quick-Switch Palette (${paletteKeyLabel} · Alt+K)`}
            aria-label="Open Celestia Quick-Switch Palette"
            aria-keyshortcuts="Control+K Meta+K Alt+K"
            className="h-6 px-2 rounded-[var(--cel-r-control)] border inline-flex items-center gap-1.5 text-[11px] transition hover:bg-[var(--cel-hover)] whitespace-nowrap"
            style={{
              backgroundColor: "var(--cel-deck)",
              borderColor: "var(--cel-hairline)",
              color: "var(--cel-text-2)",
            }}
          >
            <Search className="w-3 h-3" style={{ color: "var(--cel-cyan)" }} />
            <kbd
              className="font-mono text-[10px]"
              style={{ color: "var(--cel-text-3)" }}
            >
              {paletteKeyLabel}
            </kbd>
          </button>
        </div>
      </div>

      {/* Tier 2: Grouped Module Navigation Rail (34px, fits <= 990px at 1280px) */}
      <div
        className="h-[34px] px-3 flex items-center justify-between gap-2"
        style={{ backgroundColor: "var(--cel-deck)" }}
      >
        <nav
          aria-label="Celestia modules"
          className="flex items-center gap-1 overflow-x-auto min-w-0 py-0.5"
        >
          {CELESTIA_MODULES.map((m, idx) => {
            const Icon = MODULE_ICONS[m.id];
            const active = tab === m.id;
            const hasActiveOp = activeTabs.has(m.id);
            const showDivider = idx > 0 && CELESTIA_MODULES[idx - 1].group !== m.group;
            const activeAccent =
              m.group === "governance"
                ? "var(--cel-gold)"
                : m.group === "vitality"
                ? "var(--cel-state-autonomy)"
                : "var(--cel-cyan)";

            return (
              <div key={m.id} className="inline-flex items-center shrink-0">
                {showDivider && (
                  <span
                    aria-hidden="true"
                    className="w-px h-3.5 mx-1 shrink-0"
                    style={{ backgroundColor: "var(--cel-hairline-strong)" }}
                  />
                )}
                <button
                  type="button"
                  onClick={() => setTab(m.id)}
                  aria-current={active ? "page" : undefined}
                  title={`${m.label} (Ctrl+Shift+${m.shortcutDigit})`}
                  className="relative h-[28px] px-2.5 rounded-[var(--cel-r-control)] text-[11.5px] font-medium inline-flex items-center gap-1.5 transition whitespace-nowrap"
                  style={{
                    backgroundColor: active ? "var(--cel-elevated)" : "transparent",
                    color: active ? "var(--cel-text-1)" : "var(--cel-text-2)",
                    boxShadow: active ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
                  }}
                >
                  <Icon
                    className="w-3.5 h-3.5 shrink-0"
                    style={{ color: active ? activeAccent : "var(--cel-text-3)" }}
                  />
                  <span>{m.label}</span>
                  {hasActiveOp && (
                    <span
                      aria-label="Active background run"
                      className="w-1.5 h-1.5 rounded-full animate-pulse shrink-0"
                      style={{ backgroundColor: "var(--cel-cyan)" }}
                    />
                  )}
                  {active && (
                    <span
                      aria-hidden="true"
                      className="absolute inset-x-2 -bottom-[3px] h-[2px] rounded-full"
                      style={{ backgroundColor: activeAccent }}
                    />
                  )}
                </button>
              </div>
            );
          })}
        </nav>

        {/* Subtle Inline Ruling Entity Telemetry Callout (Lab & Vitality Tabs Only) */}
        {activeModMeta?.rulingEntityId && rulingMeta && (
          <div className="hidden xl:inline-flex items-center gap-1 shrink-0">
            <button
              type="button"
              onClick={() =>
                activeModMeta.rulingEntityId === "heavenly_principles"
                  ? setRightInspectorTab("oversight", true)
                  : selectShade(activeModMeta.rulingEntityId!, true)
              }
              title={`Inspect ${rulingMeta.name} (${rulingMeta.title})`}
              className="h-6 px-2 rounded-[var(--cel-r-chip)] border inline-flex items-center gap-1.5 font-mono text-[10px] tracking-[0.04em] transition hover:bg-[var(--cel-hover)] whitespace-nowrap"
              style={{
                backgroundColor: "var(--cel-surface)",
                borderColor: "var(--cel-hairline)",
                color: "var(--cel-text-2)",
              }}
            >
              <EntitySigil entityId={activeModMeta.rulingEntityId} size={12} />
              <span style={{ color: "var(--cel-text-1)" }}>{rulingMeta.shortName}</span>
              <span style={{ color: "var(--cel-text-3)" }}>· {activeModMeta.domainNote}</span>
            </button>

            {activeModMeta.summonAlias && (
              <button
                type="button"
                onClick={() => injectComposerPrompt(activeModMeta.summonAlias!)}
                title={`Summon ${activeModMeta.summonAlias.trim()} in main chat`}
                aria-label={`Summon ${activeModMeta.summonAlias.trim()}`}
                className="h-6 px-1.5 rounded-[var(--cel-r-chip)] border inline-flex items-center gap-1 font-mono text-[10px] transition hover:bg-[var(--cel-hover)]"
                style={{
                  backgroundColor: "var(--cel-surface)",
                  borderColor: "var(--cel-hairline)",
                  color: "var(--cel-text-3)",
                }}
              >
                <Send className="w-2.5 h-2.5" />
              </button>
            )}
          </div>
        )}
      </div>
    </header>
  );
}
