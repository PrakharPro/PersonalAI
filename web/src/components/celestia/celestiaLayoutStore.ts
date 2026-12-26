import { create } from "zustand";
import {
  LAYOUT_LIMITS,
  type CelestiaArtifactPreview,
  type CelestiaDensity,
  type CelestiaDrawerTab,
  type CelestiaInspectorTab,
  type CelestiaLayoutPreset,
  type CelestiaLayoutStore,
  type CelestiaLeftDockOverride,
  type CelestiaModalState,
  type CelestiaSplitKind,
  type CelestiaWorkspaceLayoutPrefs,
} from "./types";

export const CELESTIA_LAYOUT_STORAGE_KEY = "kiri_celestia_workspace_v1";

const VALID_PRESETS = new Set<CelestiaLayoutPreset>(["focus", "command", "telemetry"]);
const VALID_INSPECTOR_TABS = new Set<CelestiaInspectorTab>(["detail", "browse", "chamber", "oversight", "artifact"]);
const VALID_DRAWER_TABS = new Set<CelestiaDrawerTab>(["operations", "events", "audit"]);
const VALID_SPLIT_KINDS = new Set<CelestiaSplitKind>(["none", "chamber", "decree", "conclave", "tot", "arena"]);
const VALID_OVERRIDES = new Set<CelestiaLeftDockOverride>(["auto", "compact", "expanded"]);
const VALID_DENSITIES = new Set<CelestiaDensity>(["comfortable", "compact"]);

function clampNum(val: unknown, min: number, max: number, fallback: number): number {
  const n = typeof val === "number" ? val : Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

export function getPresetDefaults(preset: CelestiaLayoutPreset): CelestiaWorkspaceLayoutPrefs {
  if (preset === "focus") {
    return {
      version: 1,
      preset: "focus",
      leftDockOpen: true,
      leftDockUserOverride: "compact",
      leftDockWidth: LAYOUT_LIMITS.LEFT_DEFAULT,
      rightInspectorOpen: false,
      rightInspectorWidth: LAYOUT_LIMITS.RIGHT_DEFAULT,
      rightInspectorTab: "detail",
      rightInspectorPinned: false,
      bottomDrawerOpen: false,
      bottomDrawerHeight: LAYOUT_LIMITS.BOTTOM_DEFAULT,
      bottomDrawerTab: "operations",
      pinnedSplit: { kind: "none", ratio: LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT },
      density: "comfortable",
    };
  }
  if (preset === "telemetry") {
    return {
      version: 1,
      preset: "telemetry",
      leftDockOpen: true,
      leftDockUserOverride: "auto",
      leftDockWidth: 224,
      rightInspectorOpen: true,
      rightInspectorWidth: 332,
      rightInspectorTab: "oversight",
      rightInspectorPinned: false,
      bottomDrawerOpen: true,
      bottomDrawerHeight: LAYOUT_LIMITS.BOTTOM_DEFAULT,
      bottomDrawerTab: "operations",
      pinnedSplit: { kind: "none", ratio: LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT },
      density: "compact",
    };
  }
  // Default desktop preset: Command Split
  return {
    version: 1,
    preset: "command",
    leftDockOpen: true,
    leftDockUserOverride: "auto",
    leftDockWidth: LAYOUT_LIMITS.LEFT_DEFAULT,
    rightInspectorOpen: true,
    rightInspectorWidth: LAYOUT_LIMITS.RIGHT_DEFAULT,
    rightInspectorTab: "detail",
    rightInspectorPinned: false,
    bottomDrawerOpen: false,
    bottomDrawerHeight: LAYOUT_LIMITS.BOTTOM_DEFAULT,
    bottomDrawerTab: "operations",
    pinnedSplit: { kind: "none", ratio: LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT },
    density: "comfortable",
  };
}

function extractPrefs(s: CelestiaLayoutStore): CelestiaWorkspaceLayoutPrefs {
  return {
    version: 1,
    preset: s.preset,
    leftDockOpen: s.leftDockOpen,
    leftDockUserOverride: s.leftDockUserOverride,
    leftDockWidth: s.leftDockWidth,
    rightInspectorOpen: s.rightInspectorOpen,
    rightInspectorWidth: s.rightInspectorWidth,
    rightInspectorTab: s.rightInspectorTab,
    rightInspectorPinned: s.rightInspectorPinned,
    bottomDrawerOpen: s.bottomDrawerOpen,
    bottomDrawerHeight: s.bottomDrawerHeight,
    bottomDrawerTab: s.bottomDrawerTab,
    pinnedSplit: s.pinnedSplit,
    density: s.density,
  };
}

function hydratePrefs(): CelestiaWorkspaceLayoutPrefs {
  const base = getPresetDefaults("command");
  if (typeof window === "undefined") return base;
  try {
    const raw = window.localStorage.getItem(CELESTIA_LAYOUT_STORAGE_KEY);
    if (!raw) return base;
    const parsed = JSON.parse(raw) as Partial<CelestiaWorkspaceLayoutPrefs> | null;
    if (!parsed || typeof parsed !== "object" || parsed.version !== 1) return base;

    const preset: CelestiaLayoutPreset = VALID_PRESETS.has(parsed.preset as CelestiaLayoutPreset)
      ? (parsed.preset as CelestiaLayoutPreset)
      : base.preset;
    const rawSplit = parsed.pinnedSplit;
    const splitKind: CelestiaSplitKind =
      rawSplit && VALID_SPLIT_KINDS.has(rawSplit.kind) ? rawSplit.kind : "none";

    return {
      version: 1,
      preset,
      leftDockOpen: typeof parsed.leftDockOpen === "boolean" ? parsed.leftDockOpen : base.leftDockOpen,
      leftDockUserOverride: VALID_OVERRIDES.has(parsed.leftDockUserOverride as CelestiaLeftDockOverride)
        ? (parsed.leftDockUserOverride as CelestiaLeftDockOverride)
        : base.leftDockUserOverride,
      leftDockWidth: Math.round(
        clampNum(parsed.leftDockWidth, LAYOUT_LIMITS.LEFT_MIN, LAYOUT_LIMITS.LEFT_MAX, base.leftDockWidth)
      ),
      rightInspectorOpen:
        typeof parsed.rightInspectorOpen === "boolean" ? parsed.rightInspectorOpen : base.rightInspectorOpen,
      rightInspectorWidth: Math.round(
        clampNum(
          parsed.rightInspectorWidth,
          LAYOUT_LIMITS.RIGHT_MIN,
          LAYOUT_LIMITS.RIGHT_MAX,
          base.rightInspectorWidth
        )
      ),
      rightInspectorTab: VALID_INSPECTOR_TABS.has(parsed.rightInspectorTab as CelestiaInspectorTab)
        ? (parsed.rightInspectorTab as CelestiaInspectorTab)
        : base.rightInspectorTab,
      rightInspectorPinned:
        typeof parsed.rightInspectorPinned === "boolean"
          ? parsed.rightInspectorPinned
          : base.rightInspectorPinned,
      bottomDrawerOpen:
        typeof parsed.bottomDrawerOpen === "boolean" ? parsed.bottomDrawerOpen : base.bottomDrawerOpen,
      bottomDrawerHeight: Math.round(
        clampNum(
          parsed.bottomDrawerHeight,
          LAYOUT_LIMITS.BOTTOM_MIN,
          LAYOUT_LIMITS.BOTTOM_MAX,
          base.bottomDrawerHeight
        )
      ),
      bottomDrawerTab: VALID_DRAWER_TABS.has(parsed.bottomDrawerTab as CelestiaDrawerTab)
        ? (parsed.bottomDrawerTab as CelestiaDrawerTab)
        : base.bottomDrawerTab,
      pinnedSplit: {
        kind: splitKind,
        targetId: typeof rawSplit?.targetId === "string" ? rawSplit.targetId : undefined,
        ratio: clampNum(
          rawSplit?.ratio,
          LAYOUT_LIMITS.SPLIT_RATIO_MIN,
          LAYOUT_LIMITS.SPLIT_RATIO_MAX,
          LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT
        ),
      },
      density: VALID_DENSITIES.has(parsed.density as CelestiaDensity)
        ? (parsed.density as CelestiaDensity)
        : base.density,
    };
  } catch {
    return base;
  }
}

let persistTimer: number | null = null;

function writePrefs(prefs: CelestiaWorkspaceLayoutPrefs, immediate = true): void {
  if (typeof window === "undefined") return;
  const doWrite = () => {
    persistTimer = null;
    try {
      window.localStorage.setItem(CELESTIA_LAYOUT_STORAGE_KEY, JSON.stringify(prefs));
    } catch {
      // Ignore storage quota or private browsing errors
    }
  };
  if (persistTimer !== null) {
    window.clearTimeout(persistTimer);
    persistTimer = null;
  }
  if (immediate) {
    doWrite();
  } else {
    persistTimer = window.setTimeout(doWrite, 120);
  }
}

/**
 * Computes whether Left Dock should render as the 48px Orbital Rail
 * based on user override, viewport width, and whether global LeftRail is open.
 */
export function resolveLeftDockCompact(
  override: CelestiaLeftDockOverride,
  viewportWidth: number,
  globalRailCollapsed: boolean,
  hasPinnedSplit = false
): boolean {
  if (override === "compact") return true;
  if (override === "expanded") return false;
  // Auto rule (L2): compact to 48px Orbital Rail when LeftRail is open below 1520px,
  // or when Split-Stage Pin is active on sub-1600px monitors.
  if (!globalRailCollapsed && viewportWidth < LAYOUT_LIMITS.AUTO_COMPACT_VIEWPORT_PX) return true;
  if (hasPinnedSplit && !globalRailCollapsed && viewportWidth < 1600) return true;
  if (viewportWidth < 1280) return true;
  return false;
}

const initialPrefs = hydratePrefs();

export const useCelestiaLayoutStore = create<CelestiaLayoutStore>((set, get) => ({
  ...initialPrefs,

  // Ephemeral UI state
  quickPaletteOpen: false,
  adminMode: false,
  selectedShadeId: "reason",
  selectedEvolverDomain: "coding",
  detailFocus: "module",
  artifactPreview: null,
  activeModal: { kind: "none" },
  isResizing: false,
  mobileLeftDrawerOpen: false,
  mobileRightDrawerOpen: false,
  selectedTelemetryOpId: null,

  applyPreset: (preset) => {
    const next = getPresetDefaults(preset);
    set((s) => ({
      ...next,
      // Preserve pinnedSplit if user explicitly pinned a live stream
      pinnedSplit: s.pinnedSplit.kind !== "none" ? s.pinnedSplit : next.pinnedSplit,
      mobileLeftDrawerOpen: false,
      mobileRightDrawerOpen: false,
    }));
    writePrefs(extractPrefs(get()), true);
  },

  resetLayout: () => {
    const next = getPresetDefaults("command");
    set({
      ...next,
      mobileLeftDrawerOpen: false,
      mobileRightDrawerOpen: false,
    });
    writePrefs(extractPrefs(get()), true);
  },

  cycleLeftDock: () => {
    const s = get();
    if (!s.leftDockOpen) {
      set({ leftDockOpen: true, leftDockUserOverride: "expanded" });
    } else if (s.leftDockUserOverride === "expanded") {
      set({ leftDockOpen: true, leftDockUserOverride: "compact" });
    } else if (s.leftDockUserOverride === "compact") {
      set({ leftDockOpen: false, leftDockUserOverride: "auto" });
    } else {
      // auto -> flip explicitly to expanded so user gets immediate tactile expansion
      set({ leftDockOpen: true, leftDockUserOverride: "expanded" });
    }
    writePrefs(extractPrefs(get()), true);
  },

  setLeftDockOpen: (open) => {
    set({ leftDockOpen: open });
    writePrefs(extractPrefs(get()), true);
  },

  setLeftDockOverride: (mode) => {
    set({ leftDockUserOverride: mode, leftDockOpen: true });
    writePrefs(extractPrefs(get()), true);
  },

  setLeftDockWidth: (width, persist = false) => {
    const clamped = Math.round(
      clampNum(width, LAYOUT_LIMITS.LEFT_MIN, LAYOUT_LIMITS.LEFT_MAX, LAYOUT_LIMITS.LEFT_DEFAULT)
    );
    set({ leftDockWidth: clamped });
    writePrefs(extractPrefs(get()), persist);
  },

  toggleRightInspector: (tab) => {
    const s = get();
    if (tab && (!s.rightInspectorOpen || s.rightInspectorTab !== tab)) {
      set({ rightInspectorOpen: true, rightInspectorTab: tab });
    } else {
      set({ rightInspectorOpen: !s.rightInspectorOpen });
    }
    writePrefs(extractPrefs(get()), true);
  },

  setRightInspectorOpen: (open) => {
    set({ rightInspectorOpen: open });
    writePrefs(extractPrefs(get()), true);
  },

  setRightInspectorWidth: (width, persist = false) => {
    const clamped = Math.round(
      clampNum(width, LAYOUT_LIMITS.RIGHT_MIN, LAYOUT_LIMITS.RIGHT_MAX, LAYOUT_LIMITS.RIGHT_DEFAULT)
    );
    set({ rightInspectorWidth: clamped });
    writePrefs(extractPrefs(get()), persist);
  },

  setRightInspectorTab: (tab, autoOpen = true) => {
    set((s) => ({
      rightInspectorTab: tab,
      rightInspectorOpen: autoOpen ? true : s.rightInspectorOpen,
    }));
    writePrefs(extractPrefs(get()), true);
  },

  toggleRightInspectorPin: () => {
    set((s) => ({ rightInspectorPinned: !s.rightInspectorPinned }));
    writePrefs(extractPrefs(get()), true);
  },

  toggleBottomDrawer: (tab) => {
    const s = get();
    if (tab && (!s.bottomDrawerOpen || s.bottomDrawerTab !== tab)) {
      set({ bottomDrawerOpen: true, bottomDrawerTab: tab });
    } else {
      const nextOpen = !s.bottomDrawerOpen;
      set({
        bottomDrawerOpen: nextOpen,
        selectedTelemetryOpId: nextOpen ? s.selectedTelemetryOpId : null,
      });
    }
    writePrefs(extractPrefs(get()), true);
  },

  setBottomDrawerOpen: (open) => {
    set((s) => ({
      bottomDrawerOpen: open,
      selectedTelemetryOpId: open ? s.selectedTelemetryOpId : null,
    }));
    writePrefs(extractPrefs(get()), true);
  },

  setBottomDrawerHeight: (height, persist = false) => {
    const clamped = Math.round(
      clampNum(height, LAYOUT_LIMITS.BOTTOM_MIN, LAYOUT_LIMITS.BOTTOM_MAX, LAYOUT_LIMITS.BOTTOM_DEFAULT)
    );
    set({ bottomDrawerHeight: clamped });
    writePrefs(extractPrefs(get()), persist);
  },

  setBottomDrawerTab: (tab, autoOpen = true) => {
    set((s) => ({
      bottomDrawerTab: tab,
      bottomDrawerOpen: autoOpen ? true : s.bottomDrawerOpen,
    }));
    writePrefs(extractPrefs(get()), true);
  },

  pinSplit: (target) => {
    set((s) => ({
      pinnedSplit: {
        kind: target.kind,
        targetId: target.targetId,
        ratio: clampNum(
          target.ratio ?? s.pinnedSplit.ratio,
          LAYOUT_LIMITS.SPLIT_RATIO_MIN,
          LAYOUT_LIMITS.SPLIT_RATIO_MAX,
          LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT
        ),
      },
    }));
    writePrefs(extractPrefs(get()), true);
  },

  clearSplit: () => {
    set((s) => ({
      pinnedSplit: { kind: "none", ratio: s.pinnedSplit.ratio },
    }));
    writePrefs(extractPrefs(get()), true);
  },

  setSplitRatio: (ratio, persist = false) => {
    const clamped = clampNum(
      ratio,
      LAYOUT_LIMITS.SPLIT_RATIO_MIN,
      LAYOUT_LIMITS.SPLIT_RATIO_MAX,
      LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT
    );
    set((s) => ({
      pinnedSplit: { ...s.pinnedSplit, ratio: clamped },
    }));
    writePrefs(extractPrefs(get()), persist);
  },

  setDensity: (density) => {
    set({ density });
    writePrefs(extractPrefs(get()), true);
  },

  flushLayoutPrefs: () => {
    writePrefs(extractPrefs(get()), true);
  },

  setQuickPaletteOpen: (open) => set({ quickPaletteOpen: open }),
  setAdminMode: (enabled) => set({ adminMode: enabled }),

  selectShade: (shadeId, openInspector = false) => {
    const isMobile = typeof window !== "undefined" && window.innerWidth < 1024;
    set((s) => ({
      selectedShadeId: shadeId,
      detailFocus: "shade",
      ...(openInspector
        ? isMobile
          ? { mobileRightDrawerOpen: true, rightInspectorTab: "detail" as const }
          : {
              rightInspectorOpen: true,
              rightInspectorTab: s.rightInspectorPinned ? s.rightInspectorTab : ("detail" as const),
            }
        : {}),
    }));
    if (openInspector && !isMobile) writePrefs(extractPrefs(get()), true);
  },

  openShadeBrowser: () => {
    const isMobile = typeof window !== "undefined" && window.innerWidth < 1024;
    set({
      rightInspectorTab: "browse",
      rightInspectorOpen: true,
      mobileRightDrawerOpen: isMobile,
    });
    if (!isMobile) writePrefs(extractPrefs(get()), true);
  },

  selectEvolverDomain: (domain, openInspector = false) => {
    set((s) => ({
      selectedEvolverDomain: domain,
      detailFocus: "module",
      ...(openInspector
        ? {
            rightInspectorOpen: true,
            rightInspectorTab: s.rightInspectorPinned ? s.rightInspectorTab : ("detail" as const),
          }
        : {}),
    }));
    if (openInspector) writePrefs(extractPrefs(get()), true);
  },

  setDetailFocus: (focus) => set({ detailFocus: focus }),

  openChamberFor: (entityId, mode = "inspector") => {
    const isMobile = typeof window !== "undefined" && window.innerWidth < 1024;
    if (mode === "split" && !isMobile) {
      set((s) => ({
        pinnedSplit: {
          kind: "chamber",
          targetId: entityId,
          ratio: s.pinnedSplit.ratio || LAYOUT_LIMITS.SPLIT_RATIO_DEFAULT,
        },
        mobileLeftDrawerOpen: false,
      }));
      writePrefs(extractPrefs(get()), true);
      return;
    }
    set({
      rightInspectorTab: "chamber",
      rightInspectorOpen: true,
      mobileRightDrawerOpen: isMobile,
      mobileLeftDrawerOpen: false,
    });
    if (!isMobile) writePrefs(extractPrefs(get()), true);
  },

  openArtifactPreview: (preview: CelestiaArtifactPreview) => {
    const isMobile = typeof window !== "undefined" && window.innerWidth < 1024;
    set({
      artifactPreview: preview,
      rightInspectorTab: "artifact",
      rightInspectorOpen: true,
      mobileRightDrawerOpen: isMobile,
    });
    if (!isMobile) writePrefs(extractPrefs(get()), true);
  },

  setActiveModal: (modal: CelestiaModalState) => set({ activeModal: modal }),
  setIsResizing: (resizing) => set({ isResizing: resizing }),
  setMobileLeftDrawerOpen: (open) => set({ mobileLeftDrawerOpen: open }),
  setMobileRightDrawerOpen: (open) => set({ mobileRightDrawerOpen: open }),
  closeMobileDrawers: () => set({ mobileLeftDrawerOpen: false, mobileRightDrawerOpen: false }),
  openTelemetryForOp: (opId) => {
    set({ selectedTelemetryOpId: opId, bottomDrawerOpen: true, bottomDrawerTab: "operations" });
    writePrefs(extractPrefs(get()), true);
  },
  clearSelectedTelemetryOp: () => set({ selectedTelemetryOpId: null }),
}));
