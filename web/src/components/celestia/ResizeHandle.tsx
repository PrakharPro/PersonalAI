import { useCallback, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import type { ResizeHandleProps } from "./types";

/**
 * Accessible vertical/horizontal pointer-capture splitter.
 * - Uses Pointer Events + setPointerCapture + latestValRef (no stale-closure save bug).
 * - Sets data-celestia-resizing="true" via celestiaLayoutStore so iframes cannot steal drags.
 * - Uses canonical Astral Precision tokens: --cel-resizer-rest / --cel-resizer-hover / --cel-resizer-active.
 * - Supports keyboard arrow resizing (Shift for 3x step), Home/End, and double-click snap-to-default.
 */
export function ResizeHandle({
  orientation,
  ariaLabel,
  value,
  min,
  max,
  defaultValue,
  invertDelta = false,
  step = 16,
  onResize,
  onResizeEnd,
  className = "",
}: ResizeHandleProps) {
  const setIsResizing = useCelestiaLayoutStore((s) => s.setIsResizing);
  const [dragging, setDragging] = useState(false);
  const [hovered, setHovered] = useState(false);

  const startPosRef = useRef(0);
  const startValRef = useRef(value);
  const latestValRef = useRef(value);

  const clamp = useCallback(
    (v: number) => Math.max(min, Math.min(max, v)),
    [min, max]
  );

  const handlePointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    startPosRef.current = orientation === "vertical" ? e.clientX : e.clientY;
    startValRef.current = value;
    latestValRef.current = value;
    setDragging(true);
    setIsResizing(true);
  };

  const handlePointerMove = (e: PointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    const curPos = orientation === "vertical" ? e.clientX : e.clientY;
    const rawDelta = curPos - startPosRef.current;
    const signedDelta = invertDelta ? -rawDelta : rawDelta;
    const next = clamp(startValRef.current + signedDelta);
    latestValRef.current = next;
    onResize(next);
  };

  const finishDrag = (e: PointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // ignore release failure if unmounted
    }
    setDragging(false);
    setIsResizing(false);
    onResizeEnd?.(latestValRef.current);
  };

  const handleDoubleClick = () => {
    const next = clamp(defaultValue);
    latestValRef.current = next;
    onResize(next);
    onResizeEnd?.(next);
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const mult = e.shiftKey ? 3 : 1;
    const deltaStep = step * mult;
    let next: number | null = null;

    if (orientation === "vertical") {
      if (e.key === "ArrowRight") next = clamp(value + (invertDelta ? -deltaStep : deltaStep));
      else if (e.key === "ArrowLeft") next = clamp(value + (invertDelta ? deltaStep : -deltaStep));
    } else {
      if (e.key === "ArrowDown") next = clamp(value + (invertDelta ? -deltaStep : deltaStep));
      else if (e.key === "ArrowUp") next = clamp(value + (invertDelta ? deltaStep : -deltaStep));
    }

    if (e.key === "Home") next = min;
    else if (e.key === "End") next = max;
    else if (e.key === "Enter" || e.key === " ") next = clamp(defaultValue);

    if (next !== null) {
      e.preventDefault();
      latestValRef.current = next;
      onResize(next);
      onResizeEnd?.(next);
    }
  };

  const isVertical = orientation === "vertical";
  const lineColor = dragging
    ? "var(--cel-resizer-active)"
    : hovered
    ? "var(--cel-resizer-hover)"
    : "var(--cel-resizer-rest)";

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-orientation={orientation}
      aria-label={ariaLabel}
      aria-valuenow={Math.round(value * 100) / 100}
      aria-valuemin={min}
      aria-valuemax={max}
      title={`${ariaLabel} (double-click to reset)`}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={finishDrag}
      onPointerCancel={finishDrag}
      onDoubleClick={handleDoubleClick}
      onKeyDown={handleKeyDown}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      className={`group relative shrink-0 select-none touch-none outline-none z-20 ${
        isVertical
          ? "w-[6px] -mx-[2.5px] cursor-col-resize flex items-stretch justify-center"
          : "h-[6px] -my-[2.5px] cursor-row-resize flex items-center justify-stretch"
      } ${className}`}
    >
      <span
        aria-hidden="true"
        className="transition-colors duration-150"
        style={
          isVertical
            ? {
                width: dragging || hovered ? 2 : 1,
                height: "100%",
                backgroundColor: lineColor,
              }
            : {
                height: dragging || hovered ? 2 : 1,
                width: "100%",
                backgroundColor: lineColor,
              }
        }
      />
    </div>
  );
}
