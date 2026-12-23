"""Local-day timeline queries.

A feed that crosses local midnight counts on the day it started.
Stored UTC instants do not change when the household timezone changes.

A rolling summary window ends at the current instant. 24 hours, 48 hours,
and 7 days are durations, so a spring-forward or fall-back does not shorten
or lengthen the window.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.utils import timezone

from tracker.days import zone_or_utc
from tracker.models import Event

RANGE_WINDOWS = {
    '24h': timedelta(hours=24),
    '48h': timedelta(hours=48),
    '7d': timedelta(days=7),
}


def events_on_day(baby, day: date):
    start, end = baby.household.local_day_bounds(day)
    return (
        Event.objects.filter(
            baby=baby,
            occurred_at__gte=start,
            occurred_at__lt=end,
        )
        .select_related('created_by')
        .order_by('-occurred_at', '-recorded_at')
    )


def diaper_counts(events) -> dict[str, int]:
    counts = {choice: 0 for choice, _label in Event.DiaperType.choices}
    for event in events:
        if event.kind == Event.Kind.DIAPER and event.diaper_type in counts:
            counts[event.diaper_type] += 1
    return counts


def range_bounds(household, key: str, *, now=None) -> tuple[datetime, datetime]:
    """UTC interval `[start, end]` for a rolling window ending now."""
    now = now or timezone.now()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    if key not in RANGE_WINDOWS:
        raise ValueError(key)
    local_now = now.astimezone(zone_or_utc(household.timezone))
    local_start = local_now - RANGE_WINDOWS[key]
    return (
        local_start.astimezone(timezone.UTC),
        local_now.astimezone(timezone.UTC),
    )


def latest_diaper(baby):
    return (
        Event.objects.filter(baby=baby, kind=Event.Kind.DIAPER)
        .order_by('-occurred_at')
        .first()
    )


def time_since(instant: datetime | None, *, now=None):
    if instant is None:
        return None
    now = now or timezone.now()
    return now - instant


def change_marker(baby) -> str:
    """Cheap ETag material: latest write and how many visible rows."""
    rows = Event.objects.filter(baby=baby)
    latest = rows.order_by('-updated_at').values_list('updated_at', 'version').first()
    count = rows.count()
    if latest is None:
        return f'0:{count}'
    updated_at, version = latest
    return f'{updated_at.isoformat()}:{version}:{count}'
