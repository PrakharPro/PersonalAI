from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, time, timedelta, timezone
from typing import Final

# DeepSeek UTC peak windows (2x price), Monday-Friday:
# 01:00-04:00 UTC and 06:00-10:00 UTC (06:30-09:30 & 11:30-15:30 IST).
PEAK_WINDOWS_UTC: Final[tuple[tuple[time, time], ...]] = (
    (time(1, 0), time(4, 0)),
    (time(6, 0), time(10, 0)),
)


def _to_utc(now_utc: datetime | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _normalize_holidays(holidays: Iterable[str] | None) -> frozenset[str]:
    if not holidays:
        return frozenset()
    return frozenset(str(h).strip() for h in holidays if str(h).strip())


def is_deepseek_offpeak(
    now_utc: datetime | None = None,
    *,
    holidays: Iterable[str] | None = None,
) -> bool:
    """Return True when `now_utc` falls inside DeepSeek's 50%-off off-peak hours."""
    dt = _to_utc(now_utc)
    holiday_set = _normalize_holidays(holidays)
    if dt.strftime("%Y-%m-%d") in holiday_set:
        return True
    # Saturday (5) and Sunday (6) are off-peak all day.
    if dt.weekday() >= 5:
        return True
    tod = dt.timetz().replace(tzinfo=None)
    for start_t, end_t in PEAK_WINDOWS_UTC:
        if start_t <= tod < end_t:
            return False
    return True


def next_offpeak_utc(
    now_utc: datetime | None = None,
    *,
    holidays: Iterable[str] | None = None,
) -> datetime:
    """Return `now_utc` if already off-peak, else the next UTC datetime when off-peak begins."""
    dt = _to_utc(now_utc)
    holiday_set = _normalize_holidays(holidays)
    if is_deepseek_offpeak(dt, holidays=holiday_set):
        return dt

    tod = dt.timetz().replace(tzinfo=None)
    for start_t, end_t in PEAK_WINDOWS_UTC:
        if start_t <= tod < end_t:
            candidate = datetime.combine(dt.date(), end_t, tzinfo=timezone.utc)
            if is_deepseek_offpeak(candidate, holidays=holiday_set):
                return candidate

    # Fallback: advance to next day's 00:00 UTC if somehow needed.
    return datetime.combine(dt.date() + timedelta(days=1), time(0, 0), tzinfo=timezone.utc)


def seconds_until_offpeak(
    now_utc: datetime | None = None,
    *,
    holidays: Iterable[str] | None = None,
) -> float:
    """Return non-negative seconds until DeepSeek off-peak begins (0.0 if already off-peak)."""
    dt = _to_utc(now_utc)
    nxt = next_offpeak_utc(dt, holidays=holidays)
    return max(0.0, (nxt - dt).total_seconds())
