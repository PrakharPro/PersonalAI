import { useState } from "react";

export interface EntityVisualMeta {
  entity_id: string;
  name: string;
  shortName: string;
  title: string;
  accent: string;
  medallion_url: string;
  sigil_id:
    | "solar_crown"
    | "tesseract_prism"
    | "rift_cubes"
    | "astrolabe_dial"
    | "alchemical_chalice"
    | "eclipse_eye"
    | "compass_star";
}

const CANONICAL_META: Record<string, EntityVisualMeta> = {
  heavenly_principles: {
    entity_id: "heavenly_principles",
    name: "The Heavenly Principles",
    shortName: "Throne",
    title: "Sovereign Meta-Governor",
    accent: "#eab308",
    medallion_url: "/entities/heavenly_principles.png",
    sigil_id: "solar_crown",
  },
  reason: {
    entity_id: "reason",
    name: "Logos",
    shortName: "Logos",
    title: "Shade of Reason",
    accent: "#60a5fa",
    medallion_url: "/entities/logos.png",
    sigil_id: "tesseract_prism",
  },
  space: {
    entity_id: "space",
    name: "Asmoday",
    shortName: "Asmoday",
    title: "Shade of Space",
    accent: "#f97316",
    medallion_url: "/entities/asmoday.png",
    sigil_id: "rift_cubes",
  },
  time: {
    entity_id: "time",
    name: "Istaroth",
    shortName: "Istaroth",
    title: "Shade of Time",
    accent: "#a78bfa",
    medallion_url: "/entities/istaroth.png",
    sigil_id: "astrolabe_dial",
  },
  life: {
    entity_id: "life",
    name: "Naberius",
    shortName: "Naberius",
    title: "Shade of Life",
    accent: "#34d399",
    medallion_url: "/entities/naberius.png",
    sigil_id: "alchemical_chalice",
  },
  death: {
    entity_id: "death",
    name: "Ronova",
    shortName: "Ronova",
    title: "Shade of Death",
    accent: "#f43f5e",
    medallion_url: "/entities/ronova.png",
    sigil_id: "eclipse_eye",
  },
  kiri: {
    entity_id: "kiri",
    name: "Kiri Core",
    shortName: "Kiri",
    title: "Co-Pilot",
    accent: "#7c6cff",
    medallion_url: "/entities/kiri.png",
    sigil_id: "compass_star",
  },
};

export const ENTITY_VISUAL_META: Record<string, EntityVisualMeta> = {
  ...CANONICAL_META,
  logos: CANONICAL_META.reason,
  asmoday: CANONICAL_META.space,
  istaroth: CANONICAL_META.time,
  naberius: CANONICAL_META.life,
  ronova: CANONICAL_META.death,
  throne: CANONICAL_META.heavenly_principles,
  sovereign: CANONICAL_META.heavenly_principles,
};

export function resolveEntityVisual(entityId: string): EntityVisualMeta {
  const key = String(entityId || "kiri").trim().toLowerCase().replace(/^@/, "");
  return ENTITY_VISUAL_META[key] || CANONICAL_META.kiri;
}

export function EntitySigil({
  entityId,
  size = 16,
  className = "",
}: {
  entityId: string;
  size?: number;
  className?: string;
}) {
  const meta = resolveEntityVisual(entityId);
  const s = size;

  switch (meta.sigil_id) {
    case "solar_crown":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path d="M12 2L14.5 7.5L20 6L17 11.5L21 15L15.5 16L12 21L8.5 16L3 15L7 11.5L4 6L9.5 7.5L12 2Z" stroke={meta.accent} strokeWidth="1.6" strokeLinejoin="round" />
          <circle cx="12" cy="12" r="2.2" fill={meta.accent} />
        </svg>
      );
    case "tesseract_prism":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <polygon points="12,3 20,7.5 20,16.5 12,21 4,16.5 4,7.5" stroke={meta.accent} strokeWidth="1.6" strokeLinejoin="round" />
          <polygon points="12,7 16,9.5 16,14.5 12,17 8,14.5 8,9.5" stroke={meta.accent} strokeWidth="1.2" opacity="0.85" />
          <path d="M12 3V7M20 7.5L16 9.5M20 16.5L16 14.5M12 21V17M4 16.5L8 14.5M4 7.5L8 9.5" stroke={meta.accent} strokeWidth="1.1" opacity="0.7" />
        </svg>
      );
    case "rift_cubes":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <rect x="4" y="4" width="9" height="9" transform="rotate(8 8.5 8.5)" stroke={meta.accent} strokeWidth="1.6" />
          <rect x="11" y="11" width="9" height="9" transform="rotate(-10 15.5 15.5)" stroke={meta.accent} strokeWidth="1.6" />
          <path d="M7 17L17 7" stroke={meta.accent} strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      );
    case "astrolabe_dial":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <circle cx="12" cy="12" r="8.5" stroke={meta.accent} strokeWidth="1.5" />
          <ellipse cx="12" cy="12" rx="4.2" ry="8.5" stroke={meta.accent} strokeWidth="1.2" opacity="0.85" />
          <path d="M3.5 12H20.5M12 6.5V12L15.5 14" stroke={meta.accent} strokeWidth="1.4" strokeLinecap="round" />
        </svg>
      );
    case "alchemical_chalice":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path d="M7 6H17L15 13C14.5 14.8 13.4 15.5 12 15.5C10.6 15.5 9.5 14.8 9 13L7 6Z" stroke={meta.accent} strokeWidth="1.6" strokeLinejoin="round" />
          <path d="M12 15.5V20M8.5 20H15.5" stroke={meta.accent} strokeWidth="1.6" strokeLinecap="round" />
          <path d="M12 3C13.2 4.5 13.2 5.8 12 7C10.8 5.8 10.8 4.5 12 3Z" fill={meta.accent} />
        </svg>
      );
    case "eclipse_eye":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path d="M2.5 12C5 7.5 8.5 5.5 12 5.5C15.5 5.5 19 7.5 21.5 12C19 16.5 15.5 18.5 12 18.5C8.5 18.5 5 16.5 2.5 12Z" stroke={meta.accent} strokeWidth="1.6" strokeLinejoin="round" />
          <circle cx="12" cy="12" r="3.2" fill={meta.accent} />
          <circle cx="12" cy="12" r="1.4" fill="#090a0f" />
        </svg>
      );
    default:
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path d="M12 2.5L14.4 9.6L21.5 12L14.4 14.4L12 21.5L9.6 14.4L2.5 12L9.6 9.6L12 2.5Z" stroke={meta.accent} strokeWidth="1.6" strokeLinejoin="round" />
          <circle cx="12" cy="12" r="2" fill={meta.accent} />
        </svg>
      );
  }
}

const SIZE_PX = {
  xs: 20,
  sm: 28,
  md: 36,
  lg: 56,
  xl: 84,
} as const;

export function EntityMedallion({
  entityId,
  size = "md",
  status = "active",
  mood = "focused",
  interactive = false,
  className = "",
}: {
  entityId: string;
  size?: "xs" | "sm" | "md" | "lg" | "xl";
  status?: string;
  mood?: string;
  interactive?: boolean;
  className?: string;
}) {
  const [imgErr, setImgErr] = useState(false);
  const meta = resolveEntityVisual(entityId);
  const px = SIZE_PX[size];
  const st = String(status || "active").toLowerCase();
  const md = String(mood || "focused").toLowerCase();

  const isExiled = st === "exiled" || md === "bitter_exile";
  const isStung = st === "stripped" || md === "stung";
  const isGuarded = st === "censured" || md === "guarded";
  const isVindicated = md === "vindicated";
  const isSovereign = md === "sovereign_pride";

  let ringColor = meta.accent;
  let imgFilter = "";
  let ringStyle = "solid";
  let glowShadow = `0 0 ${size === "lg" || size === "xl" ? 18 : 8}px ${meta.accent}33`;

  if (isExiled) {
    ringColor = "#71717a";
    imgFilter = "grayscale(0.85) brightness(0.55)";
    ringStyle = "dashed";
    glowShadow = "none";
  } else if (isStung) {
    ringColor = "#f43f5e";
    ringStyle = "dashed";
    glowShadow = "0 0 14px rgba(244,63,94,0.35)";
  } else if (isGuarded) {
    ringColor = "#f59e0b";
    imgFilter = "saturate(0.78)";
    glowShadow = "0 0 10px rgba(245,158,11,0.28)";
  } else if (isVindicated) {
    ringColor = "#34d399";
    glowShadow = "0 0 18px rgba(52,211,153,0.45), 0 0 6px rgba(234,179,8,0.5)";
  } else if (isSovereign) {
    ringColor = "#eab308";
    glowShadow = `0 0 18px ${meta.accent}55, 0 0 8px rgba(234,179,8,0.4)`;
  }

  return (
    <div
      className={`relative inline-flex shrink-0 items-center justify-center rounded-full bg-[#090a0f] select-none ${
        interactive ? "transition-transform hover:scale-105 cursor-pointer" : ""
      } ${className}`}
      style={{
        width: px,
        height: px,
        border: `${px >= 48 ? 2 : 1.5}px ${ringStyle} ${ringColor}`,
        boxShadow: glowShadow,
      }}
      title={`${meta.name} — ${meta.title}${isExiled ? " (EXILED)" : ""}`}
    >
      {isSovereign && px >= 36 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute -inset-1 rounded-full border border-[#eab308]/40 animate-spin"
          style={{ animationDuration: "18s", borderStyle: "dotted" }}
        />
      )}
      {isVindicated && px >= 36 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute -inset-1 rounded-full border border-emerald-400/60 animate-pulse"
        />
      )}

      {!imgErr ? (
        <img
          src={meta.medallion_url}
          alt={`${meta.name} medallion`}
          width={px}
          height={px}
          onError={() => setImgErr(true)}
          className="w-full h-full rounded-full object-cover"
          style={imgFilter ? { filter: imgFilter } : undefined}
        />
      ) : (
        <EntitySigil entityId={meta.entity_id} size={Math.max(12, Math.round(px * 0.58))} />
      )}

      {isExiled && px >= 36 && (
        <>
          <svg
            aria-hidden="true"
            viewBox="0 0 40 40"
            className="pointer-events-none absolute inset-0 w-full h-full rounded-full opacity-80"
          >
            <line x1="6" y1="6" x2="34" y2="34" stroke="#eab308" strokeWidth="2.2" strokeLinecap="round" />
            <line x1="34" y1="6" x2="6" y2="34" stroke="#eab308" strokeWidth="2.2" strokeLinecap="round" />
          </svg>
          <span className="pointer-events-none absolute -bottom-1.5 px-1.5 py-[1px] rounded bg-zinc-900 border border-amber-500/50 text-[8px] font-bold tracking-wider text-amber-300">
            EXILED
          </span>
        </>
      )}
      {isStung && !isExiled && px >= 28 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute -top-0.5 -right-0.5 w-2.5 h-2.5 rounded-full bg-rose-500 border border-[#090a0f]"
        />
      )}
      {isVindicated && px >= 36 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute -top-1 -right-1 w-3 h-3 rounded-full bg-emerald-400 border border-amber-300 shadow"
        />
      )}
    </div>
  );
}
