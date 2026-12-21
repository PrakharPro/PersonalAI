import { useEffect, useState } from "react";
import type { CelestiaElapsedInfo, CelestiaRunRecord, CelestiaWaitTier } from "../types";

const TERMINAL_PHASES = new Set<string>(["completed", "cancelled", "errored", "timed_out"]);

export function isCelestiaPhaseTerminal(phase?: string | null): boolean {
  if (!phase) return true;
  return TERMINAL_PHASES.has(phase);
}

export function formatCelestiaElapsed(ms: number): string {
  const safe = Math.max(0, Number.isFinite(ms) ? ms : 0);
  const totalSec = safe / 1000;
  if (totalSec < 60) {
    const secs = Math.floor(totalSec);
    const tenths = Math.floor((safe % 1000) / 100);
    return `00:${String(secs).padStart(2, "0")}.${tenths}`;
  }
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function computeCelestiaWaitTier(
  elapsedMs: number,
  silenceMs: number,
  isActive: boolean
): CelestiaWaitTier {
  if (!isActive) return "active";
  if (silenceMs >= 90_000) return "unresponsive";
  if (silenceMs >= 12_000) return "extended_wait";
  if (elapsedMs >= 3_000) return "deep_compute";
  return "active";
}

export function useCelestiaElapsed(
  run?: Pick<CelestiaRunRecord, "phase" | "startedAtMs" | "lastEventAtMs" | "finishedAtMs"> | null
): CelestiaElapsedInfo {
  const isActive = Boolean(run && !isCelestiaPhaseTerminal(run.phase));
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  useEffect(() => {
    if (!isActive || !run) return;
    setNowMs(Date.now());
    const elapsed = Date.now() - run.startedAtMs;
    const intervalMs = elapsed >= 60_000 ? 1000 : 100;
    const id = window.setInterval(() => setNowMs(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [isActive, run?.startedAtMs, run?.phase]);

  if (!run) {
    return {
      elapsedMs: 0,
      silenceMs: 0,
      formatted: "00:00.0",
      waitTier: "active",
      isActive: false,
    };
  }

  const endRef = isActive ? Math.max(nowMs, run.startedAtMs) : (run.finishedAtMs ?? run.lastEventAtMs ?? run.startedAtMs);
  const elapsedMs = Math.max(0, endRef - run.startedAtMs);
  const silenceMs = isActive ? Math.max(0, nowMs - Math.max(run.lastEventAtMs, run.startedAtMs)) : 0;

  return {
    elapsedMs,
    silenceMs,
    formatted: formatCelestiaElapsed(elapsedMs),
    waitTier: computeCelestiaWaitTier(elapsedMs, silenceMs, isActive),
    isActive,
  };
}
