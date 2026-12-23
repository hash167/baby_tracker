"""Local-day timeline queries.

A feed that crosses local midnight counts on the day it started.
Stored UTC instants do not change when the household timezone changes.
"""

from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone

from tracker.models import Event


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
