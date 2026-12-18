"""Local dates, absolute deadlines and experience-weighted elapsed time."""

from __future__ import annotations

from bisect import bisect_right
from datetime import UTC, datetime, timedelta
from math import sqrt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAY = 86400


def host_zone(context):
    """Resolve the AstrBot timezone with the host's local fallback."""
    try:
        name = context.get_config().get("timezone")
        if name:
            return ZoneInfo(name)
    except (AttributeError, TypeError, ValueError, ZoneInfoNotFoundError):
        pass
    return datetime.now().astimezone().tzinfo


def journal_day(at: datetime, cut: int) -> str:
    return (at.date() - timedelta(days=int(at.hour < cut))).isoformat()


def day_bounds(day: str, cut: int, zone) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(day).replace(hour=cut, tzinfo=zone)
    return start, start + timedelta(days=1)


def sql_time(at: datetime) -> str:
    return at.astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")


def daily_slot(at: datetime, hour: int) -> datetime:
    """Return the most recent scheduled instant, including a missed night."""
    slot = at.replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot.timestamp() > at.timestamp():
        slot -= timedelta(days=1)
    return slot


class Experience:
    """Integrate the active minutes after learning, preserving pre-upgrade ages."""

    def __init__(self, since: float, minutes):
        self.since = since
        self.times = []
        self.total = [0.0]
        last_day = None
        count = 0
        for at, day in minutes:
            if day != last_day:
                count = 0
                last_day = day
            # 32 distinct minutes count as one day, 128 as two.
            increment = sqrt((count + 1) / 32) - sqrt(count / 32)
            count += 1
            self.times.append(at)
            self.total.append(self.total[-1] + increment)

    def elapsed(self, start: float, end: float) -> float:
        """Return effective idle seconds between two Unix timestamps."""
        if start >= end:
            return 0.0
        boundary = min(end, max(start, self.since))
        active = (
            self.total[bisect_right(self.times, end)]
            - self.total[bisect_right(self.times, boundary)]
        )
        return boundary - start + 0.6 * (end - boundary) + 0.4 * DAY * active
