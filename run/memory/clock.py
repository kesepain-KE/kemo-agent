"""UTC persistence and Beijing-day boundaries for memory operations."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")


def current_time() -> datetime:
    # Keep the public clock replaceable even after a store has been opened.
    from run.memory import utc_now

    return utc_now()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def local_day(value: datetime | None = None) -> str:
    return (value or current_time()).astimezone(BEIJING).date().isoformat()


def is_active(row, now: datetime) -> bool:
    if row is None or ("paused" in row.keys() and row["paused"]):
        return False
    expires = parse_time(row["expires_at"])
    return row["expires_at"] is None or expires is not None and expires > now


def midnight(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), time.min, BEIJING).astimezone(timezone.utc)


def deadline(day: str, days: int) -> str:
    """Day 1 is the start date itself. The returned upper bound is exclusive."""
    return iso(midnight(day) + timedelta(days=days))
