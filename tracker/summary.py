"""Local-day and rolling-range timeline totals.

A feed that crosses local midnight counts on the day it started.
Stored UTC instants do not change when the household timezone changes.

A range is a rolling window that ends at the current instant. The end and
the start are expressed in the household timezone, then compared to the
stored UTC instants. 24 hours, 48 hours, and 7 days are durations, so a
spring-forward or fall-back does not shorten or lengthen the window.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Q, Sum
from django.utils import timezone

from tracker.feeds import current_side, display_totals, open_feed
from tracker.models import Event
from tracker.policy import VISIBLE_KINDS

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
OTHER_KIND_LABELS = {
    Event.Kind.SLEEP: 'Sleep',
    Event.Kind.GROWTH: 'Growth',
    Event.Kind.MEDICAL: 'Medical',
    Event.Kind.BABY_FIRST: 'Baby First',
    Event.Kind.UNKNOWN: 'Unknown',
    Event.Kind.EVENT: 'Event',
}


def events_on_day(baby, day: date, *, kind: str | None = None):
    start, end = baby.household.local_day_bounds(day)
    kinds = (kind,) if kind else VISIBLE_KINDS
    return (
        Event.objects.filter(
            baby=baby,
            kind__in=kinds,
            occurred_at__gte=start,
            occurred_at__lt=end,
        )
        .select_related('created_by')
        .order_by('-occurred_at', '-recorded_at')
    )


def group_local_days(household, events):
    buckets: dict[date, list] = defaultdict(list)
    for event in events:
        buckets[household.local_date(event.occurred_at)].append(event)
    return dict(buckets)


def diaper_counts(events) -> dict[str, int]:
    counts = {choice: 0 for choice, _label in Event.DiaperType.choices}
    for event in events:
        if event.kind == Event.Kind.DIAPER and event.diaper_type in counts:
            counts[event.diaper_type] += 1
    return counts


def day_feed_totals(events) -> tuple[int, int, int]:
    left = 0
    right = 0
    count = 0
    for event in events:
        if event.kind != Event.Kind.FEED:
            continue
        event_left, event_right = display_totals(event)
        left += event_left or 0
        right += event_right or 0
        count += 1
    return left, right, count


def range_bounds(household, key: str, *, now=None) -> tuple[datetime, datetime]:
    """UTC interval `[start, end]` for a rolling window ending now.

    `end` is the current instant. `start` is that instant minus the window,
    computed after converting now into the household timezone.
    """
    now = now or timezone.now()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    if key == RANGE_ALL:
        return datetime(1970, 1, 1, tzinfo=timezone.UTC), now
    if key not in RANGE_WINDOWS:
        raise ValueError(key)
    local_now = now.astimezone(ZoneInfo(household.timezone))
    local_start = local_now - RANGE_WINDOWS[key]
    return (
        local_start.astimezone(timezone.UTC),
        local_now.astimezone(timezone.UTC),
    )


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


def history_kinds(name: str | None):
    """Kinds for a History card filter, or None when the name is unused."""
    if not name:
        return None
    return HISTORY_FILTERS.get(str(name).strip().lower())


def events_in_range(baby, key: str, *, now=None, kinds=None):
    """Visible and imported rows for one baby whose start falls in the window.

    One row is one event. Feed segments are not separate rows, and a
    soft-deleted row is excluded by the default manager. `kinds` limits the
    rows to one card. None means every kind.
    """
    start, end = range_bounds(baby.household, key, now=now)
    rows = Event.objects.filter(
        baby=baby,
        household=baby.household,
        occurred_at__gte=start,
        occurred_at__lte=end,
    )
    if kinds:
        rows = rows.filter(kind__in=tuple(kinds))
    return (
        rows.select_related('created_by')
        .prefetch_related('segments')
        .order_by('-occurred_at', '-recorded_at')
    )


def slice_history(rows, *, before_pk=None, limit=None):
    """Newest page of an already ordered history queryset.

    `before_pk` is the last row of the previous page. The next page is every
    row strictly older in `(-occurred_at, -recorded_at, -id)` order.
    """
    ordered = rows.order_by('-occurred_at', '-recorded_at', '-id')
    if before_pk:
        cursor = ordered.filter(pk=before_pk).first()
        if cursor is not None:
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


def summarize_history(rows):
    """Totals for a history queryset. Large windows skip per-row segment reads."""
    if rows.count() > 2500:
        return _summary_counts(rows)
    return range_summary(rows.prefetch_related('segments'))


def _summary_counts(rows) -> dict:
    """Same shape as `range_summary`, from aggregates. Feed minutes use stored seconds."""
    diapers = {choice: 0 for choice, _label in Event.DiaperType.choices}
    diaper_rows = (
        rows.filter(kind=Event.Kind.DIAPER)
        .values('diaper_type')
        .annotate(n=Count('pk'))
    )
    diaper_total = 0
    for row in diaper_rows:
        diaper_total += row['n']
        if row['diaper_type'] in diapers:
            diapers[row['diaper_type']] = row['n']
    feeds = rows.filter(kind=Event.Kind.FEED).aggregate(
        n=Count('pk'),
        left=Sum('left_seconds'),
        right=Sum('right_seconds'),
    )
    left = int(feeds['left'] or 0)
    right = int(feeds['right'] or 0)
    kind_rows = {
        row['kind']: row['n'] for row in rows.values('kind').annotate(n=Count('pk'))
    }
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
            'volume_ml': None,
        },
        'pumps': {
            'total': kind_rows.get(Event.Kind.PUMP, 0),
            'volume_ml': None,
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


def _collect_ml(bucket: list, event) -> None:
    raw = (event.archive or {}).get('volume_ml')
    if raw is None:
        return
    bucket.append(float(raw))


def latest_diaper(baby):
    return (
        Event.objects.filter(baby=baby, kind=Event.Kind.DIAPER)
        .order_by('-occurred_at')
        .first()
    )


def latest_feed(baby):
    return (
        Event.objects.filter(baby=baby, kind=Event.Kind.FEED)
        .order_by('-occurred_at')
        .first()
    )


def last_side_used(baby) -> str:
    active = open_feed(baby)
    if active is not None:
        return current_side(active)
    finished = (
        Event.objects.filter(
            baby=baby,
            kind=Event.Kind.FEED,
            feed_state=Event.FeedState.FINISHED,
        )
        .order_by('-occurred_at')
        .first()
    )
    if finished is None:
        return ''
    return finished.end_side or finished.start_side or ''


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
