"""Local-day and rolling-range timeline totals.

A feed that crosses local midnight counts on the day it started.
Stored UTC instants do not change when the household timezone changes.

A rolling summary window ends at the current instant. 24 hours, 48 hours,
7 days, and 30 days are durations, so a spring-forward or fall-back does
not shorten or lengthen the window. Queries stay on the given baby and
household, and the default manager hides soft-deleted rows.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

from django.db.models import Count, Q, Sum
from django.utils import timezone

from tracker.feeds import display_totals
from tracker.models import Event
from tracker.trends import volume_ml

RANGE_WINDOWS = {
    '24h': timedelta(hours=24),
    '48h': timedelta(hours=48),
    '7d': timedelta(days=7),
    '30d': timedelta(days=30),
}
RANGE_ALL = 'all'
RANGE_LABELS = {
    '24h': 'Last 24 hours',
    '48h': 'Last 48 hours',
    '7d': 'Last 7 days',
    '30d': 'Last 30 days',
    RANGE_ALL: 'All time',
}
RANGE_LINKS = (
    ('24h', '24 hours'),
    ('48h', '48 hours'),
    ('7d', '7 days'),
    ('30d', '30 days'),
    (RANGE_ALL, 'All time'),
)
# 30 days and all time can be thousands of rows. Render a page, then older rows.
PAGED_RANGES = frozenset({'30d', RANGE_ALL})
HISTORY_PAGE_SIZE = 200
SUMMARY_FULL_LIMIT = 2500
OTHER_KIND_LABELS = {
    Event.Kind.SLEEP: 'Sleep',
    Event.Kind.GROWTH: 'Growth',
    Event.Kind.MEDICAL: 'Medical',
    Event.Kind.BABY_FIRST: 'Baby First',
    Event.Kind.UNKNOWN: 'Unknown',
    Event.Kind.EVENT: 'Event',
}
# Card filters. Feed covers breast, bottle, and solids. An unknown name is
# not a filter.
HISTORY_FILTERS = {
    'pump': (Event.Kind.PUMP,),
    'diaper': (Event.Kind.DIAPER,),
    'sleep': (Event.Kind.SLEEP,),
    'feed': (Event.Kind.FEED, Event.Kind.BOTTLE, Event.Kind.SOLIDS),
}
HISTORY_FILTER_LABELS = {
    'pump': 'Pump',
    'diaper': 'Diaper',
    'sleep': 'Sleep',
    'feed': 'Feed',
}
KIND_CHOICES = (
    ('', 'All'),
    ('feed', 'Feed'),
    ('pump', 'Pump'),
    ('diaper', 'Diaper'),
    ('sleep', 'Sleep'),
)


def _visible(baby):
    return Event.objects.filter(
        baby=baby,
        household=baby.household,
        deleted_at__isnull=True,
    )


def events_on_day(baby, day: date):
    start, end = baby.household.local_day_bounds(day)
    return (
        _visible(baby)
        .filter(occurred_at__gte=start, occurred_at__lt=end)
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
    del household
    now = now or timezone.now()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    if key == RANGE_ALL:
        return datetime(1970, 1, 1, tzinfo=UTC), now
    if key not in RANGE_WINDOWS:
        raise ValueError(key)
    utc_now = now.astimezone(UTC)
    return (utc_now - RANGE_WINDOWS[key], utc_now)


def history_kinds(name: str | None):
    """Kinds for a History card filter, or None when the name is unused."""
    if not name:
        return None
    return HISTORY_FILTERS.get(str(name).strip().lower())


def events_in_range(baby, key: str, *, now=None, kinds=None):
    """Visible rows for one baby whose start falls in the window.

    One row is one event. Feed segments are not separate rows. Soft-deleted
    rows stay out. `kinds` limits the rows to one card. None means every kind.
    """
    start, end = range_bounds(baby.household, key, now=now)
    rows = _visible(baby).filter(occurred_at__gte=start, occurred_at__lte=end)
    if kinds:
        rows = rows.filter(kind__in=tuple(kinds))
    return (
        rows.select_related('created_by')
        .prefetch_related('segments')
        .order_by('-occurred_at', '-recorded_at')
    )


def slice_history(rows, *, before_pk=None, limit=None, baby=None):
    """Newest page of an already ordered history queryset.

    `before_pk` is the last row of the previous page. The next page is every
    row strictly older in `(-occurred_at, -recorded_at, -id)` order.
    A deleted or filtered-out cursor still pages from that row's stored
    timestamps, so Load more does not hide the rest of the list.
    """
    ordered = rows.order_by('-occurred_at', '-recorded_at', '-id')
    if before_pk:
        cursor = ordered.filter(pk=before_pk).first()
        if cursor is None:
            lookup = Event.all_objects.filter(pk=before_pk)
            if baby is not None:
                lookup = lookup.filter(baby=baby, household=baby.household)
            cursor = lookup.first()
        if cursor is None:
            return [], None
        ordered = ordered.filter(
            Q(occurred_at__lt=cursor.occurred_at)
            | Q(
                occurred_at=cursor.occurred_at,
                recorded_at__lt=cursor.recorded_at,
            )
            | Q(
                occurred_at=cursor.occurred_at,
                recorded_at=cursor.recorded_at,
                id__lt=cursor.id,
            )
        )
    if limit is None:
        return list(ordered), None
    window = list(ordered[: limit + 1])
    page = window[:limit]
    if len(window) <= limit or not page:
        return page, None
    return page, str(page[-1].pk)


def empty_history_summary() -> dict:
    return {
        'diapers': {'total': 0, 'wet': 0, 'dirty': 0, 'both': 0, 'dry': 0},
        'feeds': {'total': 0, 'left': 0, 'right': 0, 'duration': 0},
        'bottles': {'total': 0, 'volume_ml': None},
        'pumps': {'total': 0, 'volume_ml': None},
        'other': [],
    }


def summarize_history(rows):
    """Totals for a history queryset. Large windows skip per-row segment reads."""
    if rows.count() > SUMMARY_FULL_LIMIT:
        return _summary_counts(rows)
    return range_summary(rows.prefetch_related('segments'))


def _summary_counts(rows) -> dict:
    """Same shape as `range_summary`. Counts use aggregates; volumes and feeds do not."""
    diapers = {choice: 0 for choice, _label in Event.DiaperType.choices}
    diaper_rows = (
        rows.filter(kind=Event.Kind.DIAPER)
        .order_by()
        .values('diaper_type')
        .annotate(n=Count('pk'))
    )
    diaper_total = 0
    for row in diaper_rows:
        diaper_total += row['n']
        if row['diaper_type'] in diapers:
            diapers[row['diaper_type']] += row['n']
    feeds = rows.filter(kind=Event.Kind.FEED).aggregate(
        n=Count('pk'),
        left=Sum('left_seconds'),
        right=Sum('right_seconds'),
    )
    left = int(feeds['left'] or 0)
    right = int(feeds['right'] or 0)
    kind_rows: dict[str, int] = {}
    for row in rows.order_by().values('kind').annotate(n=Count('pk')):
        kind_rows[row['kind']] = kind_rows.get(row['kind'], 0) + row['n']
    bottle_ml = []
    pump_ml = []
    for event in rows.filter(kind=Event.Kind.BOTTLE):
        _collect_ml(bottle_ml, event)
    for event in rows.filter(kind=Event.Kind.PUMP):
        _collect_ml(pump_ml, event)
    feed_left = 0
    feed_right = 0
    feed_rows = rows.filter(kind=Event.Kind.FEED).prefetch_related('segments')
    for event in feed_rows:
        event_left, event_right = display_totals(event)
        feed_left += _seconds(event_left)
        feed_right += _seconds(event_right)
    if feeds['n']:
        left = feed_left
        right = feed_right
    return {
        'diapers': {'total': diaper_total, **diapers},
        'feeds': {
            'total': feeds['n'] or 0,
            'left': left,
            'right': right,
            'duration': left + right,
        },
        'bottles': {
            'total': kind_rows.get(Event.Kind.BOTTLE, 0),
            'volume_ml': sum(bottle_ml) if bottle_ml else None,
        },
        'pumps': {
            'total': kind_rows.get(Event.Kind.PUMP, 0),
            'volume_ml': sum(pump_ml) if pump_ml else None,
        },
        'other': [
            {
                'kind': kind,
                'label': label,
                'count': kind_rows.get(kind, 0),
            }
            for kind, label in OTHER_KIND_LABELS.items()
        ],
    }


def _seconds(value) -> int:
    if value is None:
        return 0
    return int(value)


def range_summary(events) -> dict:
    """Counts for one already-filtered list of events. Each event once."""
    diapers = {choice: 0 for choice, _label in Event.DiaperType.choices}
    diaper_total = 0
    feed_total = 0
    left = 0
    right = 0
    bottle_total = 0
    bottle_ml = []
    pump_total = 0
    pump_ml = []
    others = {kind: 0 for kind in OTHER_KIND_LABELS}
    seen = set()
    for event in events:
        if event.pk in seen:
            continue
        seen.add(event.pk)
        if event.kind == Event.Kind.DIAPER:
            diaper_total += 1
            if event.diaper_type in diapers:
                diapers[event.diaper_type] += 1
            continue
        if event.kind == Event.Kind.FEED:
            feed_total += 1
            event_left, event_right = display_totals(event)
            left += _seconds(event_left)
            right += _seconds(event_right)
            continue
        if event.kind == Event.Kind.BOTTLE:
            bottle_total += 1
            _collect_ml(bottle_ml, event)
            continue
        if event.kind == Event.Kind.PUMP:
            pump_total += 1
            _collect_ml(pump_ml, event)
            continue
        if event.kind in others:
            others[event.kind] += 1
    return {
        'diapers': {'total': diaper_total, **diapers},
        'feeds': {
            'total': feed_total,
            'left': left,
            'right': right,
            'duration': left + right,
        },
        'bottles': {
            'total': bottle_total,
            'volume_ml': sum(bottle_ml) if bottle_ml else None,
        },
        'pumps': {
            'total': pump_total,
            'volume_ml': sum(pump_ml) if pump_ml else None,
        },
        'other': [
            {'kind': kind, 'label': label, 'count': others[kind]}
            for kind, label in OTHER_KIND_LABELS.items()
        ],
    }


_NUMBER_ERRORS = (TypeError, ValueError, OverflowError)


def _collect_ml(bucket: list, event) -> None:
    try:
        amount = volume_ml(event.archive or {})
    except _NUMBER_ERRORS:
        return
    if amount and math.isfinite(amount):
        bucket.append(amount)


def latest_diaper(baby):
    return (
        _visible(baby).filter(kind=Event.Kind.DIAPER).order_by('-occurred_at').first()
    )


def time_since(instant: datetime | None, *, now=None):
    if instant is None:
        return None
    now = now or timezone.now()
    return now - instant


def change_marker(baby) -> str:
    """Cheap ETag material: latest write and how many visible rows."""
    rows = _visible(baby)
    latest = rows.order_by('-updated_at').values_list('updated_at', 'version').first()
    count = rows.count()
    if latest is None:
        return f'0:{count}'
    updated_at, version = latest
    return f'{updated_at.isoformat()}:{version}:{count}'
