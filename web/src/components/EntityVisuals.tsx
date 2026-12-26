import { useState } from "react";

export interface EntityVisualMeta {
  entity_id: string;
  name: string;
  shortName: string;
  title: string;
  /** Calibrated hex accent preserved for legacy alpha-concat callers (e.g. `${accent}45`). */
  accent: string;
  /** 3-theme WCAG-AA CSS variable accent for Celestia orbital components. */
  accentVar: string;
  medallion_url: string;
  sigil_id:
    | "solar_crown"
    | "tesseract_prism"
    | "rift_cubes"
    | "astrolabe_dial"
    | "alchemical_chalice"
    | "eclipse_eye"
    | "balance_scales"
    | "aegis_owl"
    | "compass_star";
}

const CANONICAL_META: Record<string, EntityVisualMeta> = {
  heavenly_principles: {
    entity_id: "heavenly_principles",
    name: "The Heavenly Principles",
    shortName: "Throne",
    title: "Sovereign Meta-Governor",
    accent: "#e6b85c",
    accentVar: "var(--cel-ent-sovereign, #e6b85c)",
    medallion_url: "/entities/heavenly_principles.png",
    sigil_id: "solar_crown",
  },
  athena: {
    entity_id: "athena",
    name: "Athena",
    shortName: "Athena",
    title: "Prime Minister · Sovereign Architect",
    accent: "#a78bfa",
    accentVar: "var(--cel-iris, #a78bfa)",
    medallion_url: "",
    sigil_id: "aegis_owl",
  },
  reason: {
    entity_id: "reason",
    name: "Logos",
    shortName: "Logos",
    title: "Shade of Reason",
    accent: "#68b5ff",
    accentVar: "var(--cel-ent-reason, #68b5ff)",
    medallion_url: "/entities/logos.png",
    sigil_id: "tesseract_prism",
  },
  space: {
    entity_id: "space",
    name: "Asmoday",
    shortName: "Asmoday",
    title: "Shade of Space",
    accent: "#f28c52",
    accentVar: "var(--cel-ent-space, #f28c52)",
    medallion_url: "/entities/asmoday.png",
    sigil_id: "rift_cubes",
  },
  time: {
    entity_id: "time",
    name: "Istaroth",
    shortName: "Istaroth",
    title: "Shade of Time",
    accent: "#b197fc",
    accentVar: "var(--cel-ent-time, #b197fc)",
    medallion_url: "/entities/istaroth.png",
    sigil_id: "astrolabe_dial",
  },
  life: {
    entity_id: "life",
    name: "Naberius",
    shortName: "Naberius",
    title: "Shade of Life",
    accent: "#4adeb0",
    accentVar: "var(--cel-ent-life, #4adeb0)",
    medallion_url: "/entities/naberius.png",
    sigil_id: "alchemical_chalice",
  },
  death: {
    entity_id: "death",
    name: "Ronova",
    shortName: "Ronova",
    title: "Shade of Death",
    accent: "#f0627c",
    accentVar: "var(--cel-ent-death, #f0627c)",
    medallion_url: "/entities/ronova.png",
    sigil_id: "eclipse_eye",
  },
  economy: {
    entity_id: "economy",
    name: "Gremory",
    shortName: "Gremory",
    title: "Iron Chancellor · Spymaster",
    accent: "#22d3ee",
    accentVar: "var(--cel-ent-economy, #22d3ee)",
    medallion_url: "/entities/gremory.png",
    sigil_id: "balance_scales",
  },
  kiri: {
    entity_id: "kiri",
    name: "Kiri Core",
    shortName: "Kiri",
    title: "Co-Pilot",
    accent: "#8b7dff",
    accentVar: "var(--cel-ent-kiri, #8b7dff)",
    medallion_url: "/entities/kiri.png",
    sigil_id: "compass_star",
  },
  user: {
    entity_id: "user",
    name: "You",
    shortName: "You",
    title: "Primordial Voice",
    accent: "#22d3ee",
    accentVar: "var(--cel-cyan, #22d3ee)",
    medallion_url: "",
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
  gremory: CANONICAL_META.economy,
  throne: CANONICAL_META.heavenly_principles,
  sovereign: CANONICAL_META.heavenly_principles,
  prime_minister: CANONICAL_META.athena,
  chancellery: CANONICAL_META.athena,
  pm: CANONICAL_META.athena,
};

export function resolveEntityVisual(entityId: string): EntityVisualMeta {
  const key = String(entityId || "kiri").trim().toLowerCase().replace(/^@/, "");
  return ENTITY_VISUAL_META[key] || CANONICAL_META.kiri;
}

export function EntitySigil({
  entityId,
  size = 16,
  tone = "accent",
  className = "",
}: {
  entityId: string;
  size?: number;
  tone?: "accent" | "mono";
  className?: string;
}) {
  const meta = resolveEntityVisual(entityId);
  const s = size;
  const strokeColor = tone === "mono" ? "currentColor" : meta.accentVar;

  switch (meta.sigil_id) {
    case "solar_crown":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path
            d="M12 2.5L14.3 7.6L19.8 6.2L16.9 11.4L20.8 14.8L15.4 15.8L12 20.8L8.6 15.8L3.2 14.8L7.1 11.4L4.2 6.2L9.7 7.6L12 2.5Z"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <circle cx="12" cy="12" r="2" fill={strokeColor} />
        </svg>
      );
    case "tesseract_prism":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <polygon
            points="12,3 20,7.5 20,16.5 12,21 4,16.5 4,7.5"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <polygon
            points="12,7.2 16,9.5 16,14.5 12,16.8 8,14.5 8,9.5"
            stroke={strokeColor}
            strokeWidth="1.15"
            opacity="0.85"
          />
          <path
            d="M12 3V7.2M20 7.5L16 9.5M20 16.5L16 14.5M12 21V16.8M4 16.5L8 14.5M4 7.5L8 9.5"
            stroke={strokeColor}
            strokeWidth="1.05"
            opacity="0.7"
          />
        </svg>
      );
    case "rift_cubes":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <rect x="4" y="4" width="9" height="9" transform="rotate(8 8.5 8.5)" stroke={strokeColor} strokeWidth="1.35" />
          <rect x="11" y="11" width="9" height="9" transform="rotate(-10 15.5 15.5)" stroke={strokeColor} strokeWidth="1.35" />
          <path d="M7.5 16.5L16.5 7.5" stroke={strokeColor} strokeWidth="1.3" strokeLinecap="round" />
        </svg>
      );
    case "astrolabe_dial":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <circle cx="12" cy="12" r="8.5" stroke={strokeColor} strokeWidth="1.35" />
          <ellipse cx="12" cy="12" rx="4.1" ry="8.5" stroke={strokeColor} strokeWidth="1.1" opacity="0.82" />
          <path d="M3.5 12H20.5M12 6.8V12L15.4 13.9" stroke={strokeColor} strokeWidth="1.3" strokeLinecap="round" />
        </svg>
      );
    case "alchemical_chalice":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path
            d="M7 6.2H17L15 13C14.5 14.7 13.4 15.4 12 15.4C10.6 15.4 9.5 14.7 9 13L7 6.2Z"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <path d="M12 15.4V20M8.5 20H15.5" stroke={strokeColor} strokeWidth="1.35" strokeLinecap="round" />
          <path d="M12 3C13.1 4.4 13.1 5.6 12 6.8C10.9 5.6 10.9 4.4 12 3Z" fill={strokeColor} />
        </svg>
      );
    case "eclipse_eye":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path
            d="M2.5 12C5 7.6 8.5 5.6 12 5.6C15.5 5.6 19 7.6 21.5 12C19 16.4 15.5 18.4 12 18.4C8.5 18.4 5 16.4 2.5 12Z"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <circle cx="12" cy="12" r="3" fill={strokeColor} />
          <circle cx="12" cy="12" r="1.3" fill="var(--cel-void, #07080c)" />
        </svg>
      );
    case "balance_scales":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path d="M12 4V19.5M8.5 19.5H15.5M5.5 8H18.5" stroke={strokeColor} strokeWidth="1.35" strokeLinecap="round" />
          <path d="M5.5 8L3.3 13.5H7.7L5.5 8ZM18.5 8L16.3 13.5H20.7L18.5 8Z" stroke={strokeColor} strokeWidth="1.2" strokeLinejoin="round" />
          <polygon points="12,5.5 13.6,8 12,10.5 10.4,8" fill={strokeColor} />
        </svg>
      );
    case "aegis_owl":
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path
            d="M12 2.8L19.5 6.2V12.2C19.5 16.4 16.3 19.6 12 21.2C7.7 19.6 4.5 16.4 4.5 12.2V6.2L12 2.8Z"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <path d="M8.4 9.5L12 11.4L15.6 9.5M12 11.4V17.2" stroke={strokeColor} strokeWidth="1.2" strokeLinecap="round" strokeLinejoin="round" />
          <circle cx="9.6" cy="9.2" r="1.15" fill={strokeColor} />
          <circle cx="14.4" cy="9.2" r="1.15" fill={strokeColor} />
        </svg>
      );
    default:
      return (
        <svg width={s} height={s} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
          <path
            d="M12 2.6L14.3 9.7L21.4 12L14.3 14.3L12 21.4L9.7 14.3L2.6 12L9.7 9.7L12 2.6Z"
            stroke={strokeColor}
            strokeWidth="1.35"
            strokeLinejoin="round"
          />
          <circle cx="12" cy="12" r="1.9" fill={strokeColor} />
        </svg>
      );
  }
}

const SIZE_PX = {
  xs: 20,
  sm: 28,
  md: 36,
  lg: 52,
  xl: 76,
} as const;

export function EntityMedallion({
  entityId,
  size = "md",
  status = "active",
  mood = "focused",
  interactive = false,
  variant = "orbital",
  working = false,
  className = "",
}: {
  entityId: string;
  size?: "xs" | "sm" | "md" | "lg" | "xl";
  status?: string;
  mood?: string;
  interactive?: boolean;
  variant?: "orbital" | "medallion";
  working?: boolean;
  className?: string;
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const meta = resolveEntityVisual(entityId);
  const imgErr = failedUrl === meta.medallion_url;
  const px = SIZE_PX[size];
  const st = String(status || "active").toLowerCase();
  const md = String(mood || "focused").toLowerCase();

  const isExiled = st === "exiled" || md === "bitter_exile";
  const isStung = st === "stripped" || md === "stung";
  const isGuarded = st === "censured" || md === "guarded";
  const isVindicated = md === "vindicated";
  const isSovereign = meta.entity_id === "heavenly_principles" || md === "sovereign_pride";

  let arcStroke = meta.accentVar;
  let imgFilter = "";

  if (isExiled) {
    arcStroke = "var(--cel-state-idle, #7a88a2)";
    imgFilter = "grayscale(0.9) contrast(0.92) brightness(0.66)";
  } else if (isStung) {
    arcStroke = "var(--cel-state-err, #f45d74)";
  } else if (isGuarded) {
    arcStroke = "var(--cel-state-warn, #f0b429)";
    imgFilter = "saturate(0.82)";
  } else if (isVindicated) {
    arcStroke = "var(--cel-state-ok, #34d399)";
  } else if (isSovereign) {
    arcStroke = "var(--cel-gold, #e6b85c)";
  }

  // Geometry for SVG orbital astrolabe ring (viewBox 0 0 48 48, r=21 -> circumference ~131.95)
  const ringR = 21.5;
  const ringCirc = 2 * Math.PI * ringR;
  const calArc = ringCirc * (64 / 360);
  const workArc = ringCirc * (72 / 360);
  const showAstrolabe = variant === "orbital" && px >= 24;

  return (
    <div
      className={`relative inline-flex shrink-0 items-center justify-center rounded-full select-none ${
        interactive ? "transition-transform duration-150 hover:scale-[1.04] cursor-pointer" : ""
      } ${className}`}
      style={{
        width: px,
        height: px,
        backgroundColor: "var(--cel-void, #07080c)",
        border: showAstrolabe
          ? "1px solid var(--cel-hairline-strong, rgba(226,232,255,0.18))"
          : `1.5px solid ${arcStroke}`,
      }}
      title={`${meta.name} — ${meta.title}${isExiled ? " (EXILED)" : ""}`}
    >
      {/* Precision Orbital Astrolabe Overlay (zero blurred neon halos, zero spinning dotted borders) */}
      {showAstrolabe && (
        <svg
          aria-hidden="true"
          viewBox="0 0 48 48"
          fill="none"
          className="pointer-events-none absolute -inset-[3px] w-[calc(100%+6px)] h-[calc(100%+6px)]"
        >
          {/* Base hairline calibration track */}
          <circle
            cx="24"
            cy="24"
            r={ringR}
            stroke="var(--cel-hairline-strong, rgba(226,232,255,0.18))"
            strokeWidth="0.9"
          />

          {/* Sovereign cardinal astrolabe ticks (0° / 90° / 180° / 270°) */}
          {isSovereign && px >= 32 && (
            <g stroke="var(--cel-gold, #e6b85c)" strokeWidth="1.2" strokeLinecap="butt" opacity="0.85">
              <line x1="24" y1="0.8" x2="24" y2="3.2" />
              <line x1="24" y1="44.8" x2="24" y2="47.2" />
              <line x1="0.8" y1="24" x2="3.2" y2="24" />
              <line x1="44.8" y1="24" x2="47.2" y2="24" />
            </g>
          )}

          {/* State-encoded calibrated orbital arc */}
          {working ? (
            <>
              <circle
                cx="24"
                cy="24"
                r={ringR}
                stroke={arcStroke}
                strokeWidth="1.65"
                strokeLinecap="butt"
                strokeDasharray={`${workArc} ${ringCirc - workArc}`}
                className="cel-orbit-spin"
              />
              <circle
                cx="24"
                cy="24"
                r={ringR - 2.2}
                stroke="var(--cel-cyan, #4fd1e8)"
                strokeWidth="1"
                strokeLinecap="butt"
                opacity="0.7"
                strokeDasharray={`${ringCirc * 0.14} ${ringCirc * 0.86}`}
                className="cel-orbit-counter"
              />
            </>
          ) : isGuarded ? (
            <circle
              cx="24"
              cy="24"
              r={ringR}
              stroke={arcStroke}
              strokeWidth="1.5"
              strokeDasharray="16 28"
              transform="rotate(-90 24 24)"
            />
          ) : isVindicated ? (
            <circle
              cx="24"
              cy="24"
              r={ringR}
              stroke={arcStroke}
              strokeWidth="1.5"
              strokeDasharray={`${calArc * 1.15} ${ringCirc / 2 - calArc * 1.15}`}
              transform="rotate(-60 24 24)"
            />
          ) : (
            <circle
              cx="24"
              cy="24"
              r={ringR}
              stroke={arcStroke}
              strokeWidth="1.6"
              strokeLinecap="butt"
              strokeDasharray={`${calArc} ${ringCirc - calArc}`}
              transform="rotate(-122 24 24)"
            />
          )}

          {/* Exiled single subtle hairline slash (never blocks portrait face) */}
          {isExiled && px >= 32 && (
            <line
              x1="8.5"
              y1="39.5"
              x2="39.5"
              y2="8.5"
              stroke="var(--cel-text-3, #7c8aa4)"
              strokeWidth="1.15"
              opacity="0.72"
            />
          )}
        </svg>
      )}

      {/* Portrait Image ALWAYS rendered (V3 guarantee for HTTP 200 /entities/*.png parity); Sigil fallback only on error */}
      {!imgErr ? (
        <img
          src={meta.medallion_url}
          alt={`${meta.name} medallion`}
          width={px}
          height={px}
          onError={() => setFailedUrl(meta.medallion_url)}
          className="w-full h-full rounded-full object-cover"
          style={imgFilter ? { filter: imgFilter } : undefined}
        />
      ) : (
        <EntitySigil entityId={meta.entity_id} size={Math.max(12, Math.round(px * 0.56))} />
      )}

      {/* Clean inset micro-pip for stripped/stung state (zero dangling sticker badges) */}
      {isStung && !isExiled && px >= 28 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute top-0 right-0 w-2 h-2 rounded-full"
          style={{
            backgroundColor: "var(--cel-state-err, #f45d74)",
            boxShadow: "0 0 0 1.5px var(--cel-surface, #0f121b)",
          }}
        />
      )}
    </div>
  );
}
