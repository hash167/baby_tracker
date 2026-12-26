"""Activity cards and the summary sheet.

Times use the household timezone. A feed with several segments counts once.
Volumes are stored as millilitres. This module does not log row contents.
Queries stay on the given baby and household.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

from tracker.bottles import ML_PER_FLOZ
from tracker.days import local_date, local_day_bounds, zone_or_utc
from tracker.diapers import diaper_bits
from tracker.feeds import display_totals, open_feed
from tracker.models import Event
from tracker.pumps import open_pump, pump_elapsed, shown_duration
from tracker.sleeps import open_sleep, sleep_end
from tracker.summary import range_bounds

SUMMARY_RANGES = ('today', '24h', '48h', '7d')
SUMMARY_LABELS = {
    'today': 'Today',
    '24h': 'Last 24 hours',
    '48h': 'Last 48 hours',
    '7d': 'Last 7 days',
}


def summary_range(value: str | None) -> str:
    if value in SUMMARY_RANGES:
        return value
    return 'today'


def ago_label(delta) -> str:
    if delta is None:
        return '—'
    total = max(int(delta.total_seconds()), 0)
    minutes, _seconds = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f'{days}d {hours}h ago'
    if hours:
        return f'{hours}h {minutes}m ago'
    return f'{minutes}m ago'


def _clock(local: datetime) -> str:
    hour = str(int(local.strftime('%I')))
    return f'{hour}:{local.strftime("%M")} {local.strftime("%p")}'


def _day_phrase(day, today) -> str:
    if day == today:
        return 'Today'
    if day == today - timedelta(days=1):
        return 'Yesterday'
    return f'{day.strftime("%a %b")} {day.day}'


def when_stamp(instant: datetime, zone: str, *, now=None) -> str:
    """Today 10:31 AM, Yesterday 10:31 AM, or Fri Nov 13 · 10:31 AM."""
    tz = zone_or_utc(zone)
    local = instant.astimezone(tz)
    today = (now or timezone.now()).astimezone(tz).date()
    phrase = _day_phrase(local.date(), today)
    clock = _clock(local)
    if phrase in ('Today', 'Yesterday'):
        return f'{phrase} {clock}'
    return f'{phrase} · {clock}'


def when_span(start: datetime, end: datetime, zone: str, *, now=None) -> str:
    """Full start and end when a sleep crosses local midnight."""
    tz = zone_or_utc(zone)
    start_local = start.astimezone(tz)
    end_local = end.astimezone(tz)
    if start_local.date() == end_local.date():
        return f'{when_stamp(start, zone, now=now)}–{_clock(end_local)}'
    start_text = (
        f'{start_local.strftime("%a %b")} {start_local.day} · {_clock(start_local)}'
    )
    end_text = f'{end_local.strftime("%a %b")} {end_local.day} · {_clock(end_local)}'
    return f'{start_text} – {end_text}'


def duration_label(seconds) -> str:
    if seconds is None:
        return ''
    total = max(int(round(float(seconds))), 0)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h {minutes}m'
    if secs:
        return f'{minutes}m {secs}s'
    return f'{minutes}m'


def _clock_timer(now, *, started, base_seconds, running) -> dict:
    """Elapsed pieces a card can tick from the wall clock.

    `base_seconds` is time already finished. `started` is the open stretch.
    The browser adds `Date.now() + serverOffset - started`.
    """
    extra = 0
    if running and started is not None:
        extra = max(int((now - started).total_seconds()), 0)
    base = max(int(base_seconds), 0)
    seconds = base + extra
    return {
        'running': bool(running),
        'base_seconds': base,
        'started_at': started.isoformat() if started else '',
        'server_now': now.isoformat(),
        'seconds': seconds,
        'duration': duration_label(seconds),
    }


def _feed_live(event, now) -> dict:
    if event.feed_state != Event.FeedState.ACTIVE:
        left, right = display_totals(event, now=now)
        return _clock_timer(
            now,
            started=None,
            base_seconds=_seconds(left) + _seconds(right),
            running=False,
        )
    base = 0
    started = None
    for segment in event.segments.all():
        if segment.ended_at is None:
            if started is None or segment.started_at > started:
                started = segment.started_at
            continue
        delta = int((segment.ended_at - segment.started_at).total_seconds())
        if delta > 0:
            base += delta
    if started is None:
        left, right = display_totals(event, now=now)
        return _clock_timer(
            now,
            started=None,
            base_seconds=_seconds(left) + _seconds(right),
            running=False,
        )
    return _clock_timer(now, started=started, base_seconds=base, running=True)


def _pump_live(event, now) -> dict:
    archive = event.archive or {}
    running = archive.get('running') or ''
    since = _parse_instant(archive.get('running_since'))
    if not running or since is None or event.feed_state != Event.FeedState.ACTIVE:
        return _clock_timer(
            now,
            started=None,
            base_seconds=shown_duration(event, now=now),
            running=False,
        )
    left, right, total, _name = pump_elapsed(event, now=now)
    extra = max(int((now - since).total_seconds()), 0)
    mode = archive.get('mode') or 'sides'
    shown = total if mode == 'total' or running == 'total' else left + right
    return _clock_timer(
        now,
        started=since,
        base_seconds=max(shown - extra, 0),
        running=True,
    )


def _parse_instant(value):
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def ml_label(value) -> str:
    if value is None:
        return ''
    number = float(value)
    if number.is_integer():
        shown = str(int(number))
    else:
        shown = f'{number:.1f}'
    return f'{shown} mL'


def floz_label(ml) -> str:
    if ml is None:
        return ''
    ounces = float(ml) / ML_PER_FLOZ
    if abs(ounces - round(ounces)) < 0.05:
        return f'{round(ounces):.0f} fl oz'
    return f'{ounces:.1f} fl oz'


def _events_for(baby):
    return Event.objects.filter(baby=baby, household=baby.household)


def activity_board(baby, *, now=None) -> dict:
    now = now or timezone.now()
    zone = zone_or_utc(baby.household.timezone).key
    today = local_date(now, zone)
    start, end = local_day_bounds(today, zone)
    events = list(
        _events_for(baby)
        .filter(occurred_at__gte=start, occurred_at__lt=end)
        .prefetch_related('segments')
        .order_by('-occurred_at', '-recorded_at')
    )
    earlier_sleeps = list(
        _events_for(baby)
        .filter(kind=Event.Kind.SLEEP, occurred_at__lt=start)
        .order_by('-occurred_at', '-recorded_at')[:20]
    )
    earlier_feeds = list(
        _events_for(baby)
        .filter(kind=Event.Kind.FEED, occurred_at__lt=start)
        .prefetch_related('segments')
        .order_by('-occurred_at', '-recorded_at')[:20]
    )
    earlier_pumps = list(
        _events_for(baby)
        .filter(kind=Event.Kind.PUMP, occurred_at__lt=start)
        .order_by('-occurred_at', '-recorded_at')[:20]
    )
    feeds = [_feed_row(event, zone, now) for event in events if _is_feed_card(event)]
    for event in earlier_feeds:
        if event.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED) or (
            event.feed_ended_at is not None and event.feed_ended_at >= start
        ):
            feeds.append(_feed_row(event, zone, now))
    for row in feeds:
        row.setdefault('bar_pct', 0)
    pumps = [
        _pump_row(event, zone, now) for event in events if event.kind == Event.Kind.PUMP
    ]
    for event in earlier_pumps:
        if event.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED) or (
            event.feed_ended_at is not None and event.feed_ended_at >= start
        ):
            pumps.append(_pump_row(event, zone, now))
    diapers = [
        _diaper_row(event, zone, now)
        for event in events
        if event.kind == Event.Kind.DIAPER
    ]
    sleeps = [
        _sleep_row(event, zone, today, now)
        for event in events
        if event.kind == Event.Kind.SLEEP
    ]
    for event in earlier_sleeps:
        if event.sleep_active:
            sleeps.append(_sleep_row(event, zone, today, now))
            continue
        ended_at = _parse_instant((event.archive or {}).get('ended_at'))
        if ended_at is not None and ended_at >= start:
            sleeps.append(_sleep_row(event, zone, today, now))
    _scale(feeds, 'breast')
    _scale(feeds, 'bottle')
    _scale_all(pumps)
    _scale_all(sleeps)
    return {
        'today': today,
        'zone': zone,
        'feed': _hero_feed(baby, zone, now),
        'pump': _hero_pump(baby, zone, now),
        'diaper': _hero_diaper(baby, zone, now),
        'sleep': _hero_sleep(baby, zone, now),
        'feeds': _split(feeds),
        'pumps': _split(pumps),
        'diapers': _split(diapers),
        'sleeps': _split(sleeps),
    }


def _scale(rows: list[dict], icon: str) -> None:
    subset = [row for row in rows if row.get('icon') == icon]
    _scale_all(subset)


def _scale_all(rows: list[dict]) -> None:
    peak = max((float(row.get('bar') or 0) for row in rows), default=0) or 1
    for row in rows:
        row['bar_pct'] = round(100 * float(row.get('bar') or 0) / peak)


def sheet(baby, key: str, *, now=None) -> dict:
    now = now or timezone.now()
    key = summary_range(key)
    events = list(_sheet_events(baby, key, now=now))
    breast = [event for event in events if event.kind == Event.Kind.FEED]
    bottles = [event for event in events if event.kind == Event.Kind.BOTTLE]
    pumps = [event for event in events if event.kind == Event.Kind.PUMP]
    diapers = [event for event in events if event.kind == Event.Kind.DIAPER]
    sleeps = [event for event in events if event.kind == Event.Kind.SLEEP]
    left = 0
    right = 0
    for event in breast:
        event_left, event_right = display_totals(event, now=now)
        left += _seconds(event_left)
        right += _seconds(event_right)
    bottle_ml = 0.0
    breast_ml = 0.0
    formula_ml = 0.0
    for event in bottles:
        amount = _event_ml(event)
        bottle_ml += amount
        kind = (event.archive or {}).get('bottle_type') or ''
        if kind == 'formula':
            formula_ml += amount
        elif kind == 'mixed':
            breast_ml += amount / 2
            formula_ml += amount / 2
        else:
            breast_ml += amount
    pump_ml = sum(_event_ml(event) for event in pumps)
    diaper_counts = {name: 0 for name in ('wet', 'dirty', 'both', 'dry')}
    for event in diapers:
        if event.diaper_type in diaper_counts:
            diaper_counts[event.diaper_type] += 1
    sleep_hours = sum(_sleep_hours(event, now=now) for event in sleeps)
    return {
        'key': key,
        'label': SUMMARY_LABELS[key],
        'breast': {
            'count': len(breast),
            'total': duration_label(left + right),
            'left': duration_label(left),
            'right': duration_label(right),
        },
        'bottle': {
            'count': len(bottles),
            'ml': ml_label(bottle_ml),
            'floz': floz_label(bottle_ml),
            'breast_ml': ml_label(breast_ml),
            'formula_ml': ml_label(formula_ml),
        },
        'pump': {'count': len(pumps), 'ml': ml_label(pump_ml)},
        'diaper': {'count': len(diapers), **diaper_counts},
        'sleep': {
            'count': len(sleeps),
            'hours': f'{sleep_hours:.1f} h',
        },
    }


def _overlapping_earlier(baby, *, start) -> tuple[list, list, list]:
    earlier_sleeps = [
        event
        for event in _events_for(baby)
        .filter(kind=Event.Kind.SLEEP, occurred_at__lt=start)
        .order_by('-occurred_at', '-recorded_at')[:20]
        if event.sleep_active
        or (
            (ended_at := _parse_instant((event.archive or {}).get('ended_at')))
            is not None
            and ended_at >= start
        )
    ]
    earlier_feeds = [
        event
        for event in _events_for(baby)
        .filter(kind=Event.Kind.FEED, occurred_at__lt=start)
        .prefetch_related('segments')
        .order_by('-occurred_at', '-recorded_at')[:20]
        if event.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)
        or (event.feed_ended_at is not None and event.feed_ended_at >= start)
    ]
    earlier_pumps = [
        event
        for event in _events_for(baby)
        .filter(kind=Event.Kind.PUMP, occurred_at__lt=start)
        .order_by('-occurred_at', '-recorded_at')[:20]
        if event.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)
        or (event.feed_ended_at is not None and event.feed_ended_at >= start)
    ]
    return earlier_sleeps, earlier_feeds, earlier_pumps


def _sheet_events(baby, key: str, *, now):
    if key == 'today':
        zone = zone_or_utc(baby.household.timezone).key
        day = local_date(now, zone)
        start, end = local_day_bounds(day, zone)
        window = dict(occurred_at__gte=start, occurred_at__lt=end)
    else:
        start, end = range_bounds(baby.household, key, now=now)
        window = dict(occurred_at__gte=start, occurred_at__lte=end)
    events = list(
        _events_for(baby)
        .filter(**window)
        .prefetch_related('segments')
        .order_by('-occurred_at')
    )
    seen = {event.pk for event in events}
    earlier_sleeps, earlier_feeds, earlier_pumps = _overlapping_earlier(
        baby, start=start
    )
    for event in (*earlier_sleeps, *earlier_feeds, *earlier_pumps):
        if event.pk not in seen:
            seen.add(event.pk)
            events.append(event)
    events.sort(key=lambda item: item.occurred_at, reverse=True)
    return events


def _split(rows: list[dict]) -> dict:
    return {'preview': rows[:3], 'rest': rows[3:], 'all': rows}


def _is_feed_card(event) -> bool:
    return event.kind in (
        Event.Kind.FEED,
        Event.Kind.BOTTLE,
        Event.Kind.SOLIDS,
    )


def _hero_feed(baby, zone, now):
    active = open_feed(baby)
    if active is not None and active.household_id == baby.household_id:
        live = _feed_live(active, now)
        return {
            'ago': ago_label(now - active.occurred_at),
            'when': when_stamp(active.occurred_at, zone, now=now),
            'amount': _feed_amount(active, now) or '—',
            'kind': active.kind,
            'active': True,
            'text': 'Feeding',
            'pk': active.pk,
            **live,
        }
    event = (
        _events_for(baby)
        .filter(kind__in=(Event.Kind.FEED, Event.Kind.BOTTLE, Event.Kind.SOLIDS))
        .prefetch_related('segments')
        .order_by('-occurred_at')
        .first()
    )
    if event is None:
        return {
            'ago': '—',
            'amount': '—',
            'kind': '',
            'when': '',
            'active': False,
            'text': '',
        }
    return {
        'ago': ago_label(now - event.occurred_at),
        'when': when_stamp(event.occurred_at, zone, now=now),
        'amount': _feed_amount(event, now) or '—',
        'kind': event.kind,
        'active': False,
        'text': '',
    }


def _hero_pump(baby, zone, now):
    active = open_pump(baby)
    if active is not None and active.household_id != baby.household_id:
        active = None
    event = (
        active
        or _events_for(baby)
        .filter(kind=Event.Kind.PUMP)
        .order_by('-occurred_at')
        .first()
    )
    if event is None:
        return {
            'ago': '—',
            'amount': '—',
            'when': '',
            'active': False,
            'text': '',
        }
    live = (
        _pump_live(active, now)
        if active is not None
        else {
            'running': False,
            'base_seconds': 0,
            'started_at': '',
            'server_now': now.isoformat(),
            'duration': '',
        }
    )
    return {
        'ago': ago_label(now - event.occurred_at),
        'when': when_stamp(event.occurred_at, zone, now=now),
        'amount': _pump_amount(event),
        'active': active is not None,
        'text': 'Pumping' if active is not None else '',
        'pk': event.pk,
        **live,
    }


def _hero_diaper(baby, zone, now):
    event = (
        _events_for(baby)
        .filter(kind=Event.Kind.DIAPER)
        .order_by('-occurred_at')
        .first()
    )
    if event is None:
        return {'ago': '—', 'label': '—', 'when': ''}
    return {
        'ago': ago_label(now - event.occurred_at),
        'when': when_stamp(event.occurred_at, zone, now=now),
        'label': _diaper_word(event.diaper_type).lower() or '—',
        'type': event.diaper_type,
    }


def _hero_sleep(baby, zone, now):
    event = open_sleep(baby)
    if event is not None and event.household_id != baby.household_id:
        event = None
    if event is None:
        event = (
            _events_for(baby)
            .filter(kind=Event.Kind.SLEEP)
            .order_by('-occurred_at')
            .first()
        )
    if event is None:
        return {'text': 'No sleep logged', 'active': False}
    if event.sleep_active:
        live = _clock_timer(
            now, started=event.occurred_at, base_seconds=0, running=True
        )
        since = when_stamp(event.occurred_at, zone, now=now)
        return {
            'text': f'Sleeping since {since} for {live["duration"]}',
            'since': since,
            'active': True,
            'pk': event.pk,
            **live,
        }
    ended = sleep_end(event)
    if ended is None:
        return {'text': 'No sleep logged', 'active': False}
    return {
        'text': f'Woke up {when_stamp(ended, zone, now=now)} · {ago_label(now - ended)}',
        'active': False,
    }


def _feed_row(event, zone: str, now) -> dict:
    if event.kind == Event.Kind.SOLIDS:
        archive = event.archive or {}
        foods = (archive.get('foods') or '').strip() or 'Solids'
        return {
            'pk': event.pk,
            'clock': when_stamp(event.occurred_at, zone, now=now),
            'label': foods,
            'value': (archive.get('amount') or '').strip(),
            'bar': 0,
            'icon': 'solids',
            'kind': 'solids',
        }
    if event.kind == Event.Kind.BOTTLE:
        amount = _event_ml(event)
        bottle_type = (event.archive or {}).get('bottle_type') or ''
        label = {
            'breast_milk': 'Breast Milk',
            'formula': 'Formula',
            'mixed': 'Mixed',
        }.get(bottle_type, 'Bottle')
        return {
            'pk': event.pk,
            'clock': when_stamp(event.occurred_at, zone, now=now),
            'label': label,
            'value': ml_label(amount),
            'bar': amount,
            'icon': 'bottle',
            'kind': 'bottle',
        }
    live = _feed_live(event, now)
    return {
        'pk': event.pk,
        'clock': when_stamp(event.occurred_at, zone, now=now),
        'label': 'Breastfeed',
        'value': live['duration'],
        'bar': live['seconds'],
        'icon': 'breast',
        'kind': 'feed',
        **live,
    }


def _pump_amount(event) -> str:
    stored = (event.archive or {}).get('volume_ml')
    if stored in (None, ''):
        return '—'
    return ml_label(_event_ml(event)) or '—'


def _pump_row(event, zone: str, now) -> dict:
    stored = (event.archive or {}).get('volume_ml')
    if stored in (None, ''):
        amount = 0
        value = '—'
    else:
        amount = _event_ml(event)
        value = ml_label(amount)
    live = _pump_live(event, now)
    return {
        'pk': event.pk,
        'clock': when_stamp(event.occurred_at, zone, now=now),
        'value': value,
        'bar': amount,
        **live,
    }


def _diaper_row(event, zone: str, now) -> dict:
    archive = event.archive or {}
    bits = diaper_bits(event)
    detail = (archive.get('detail') or '').strip()
    if detail:
        bits.append(detail)
    return {
        'pk': event.pk,
        'clock': when_stamp(event.occurred_at, zone, now=now),
        'type': event.diaper_type,
        'label': _diaper_word(event.diaper_type),
        'detail': ' • '.join(bits),
        'note': event.notes or '',
    }


def _sleep_row(event, zone: str, today, now) -> dict:
    start = event.occurred_at.astimezone(zone_or_utc(zone))
    ended = sleep_end(event)
    if event.sleep_active:
        span = f'{when_stamp(event.occurred_at, zone, now=now)}–now'
        live = _clock_timer(
            now, started=event.occurred_at, base_seconds=0, running=True
        )
        seconds = live['seconds']
    elif ended is not None:
        span = when_span(event.occurred_at, ended, zone, now=now)
        seconds = (ended - event.occurred_at).total_seconds()
        live = _clock_timer(
            now, started=None, base_seconds=max(seconds, 0), running=False
        )
    else:
        span = when_stamp(event.occurred_at, zone, now=now)
        seconds = 0
        live = _clock_timer(now, started=None, base_seconds=0, running=False)
    return {
        'pk': event.pk,
        'span': span,
        'value': duration_label(seconds),
        'bar': max(seconds, 0),
        'yesterday': start.date() < today,
        'note': event.notes or '',
        **live,
    }


def _diaper_word(value: str) -> str:
    return {
        'wet': 'Wet',
        'dirty': 'Dirty',
        'both': 'Mix',
        'dry': 'Dry',
    }.get(value or '', value or '')


def _feed_amount(event, now) -> str:
    if event.kind == Event.Kind.SOLIDS:
        return ((event.archive or {}).get('amount') or '').strip()
    if event.kind == Event.Kind.BOTTLE:
        return ml_label(_event_ml(event))
    left, right = display_totals(event, now=now)
    return duration_label(_seconds(left) + _seconds(right))


def _seconds(value) -> int:
    if value is None:
        return 0
    return max(int(value), 0)


_NUMBER_ERRORS = (TypeError, ValueError)


def _event_ml(event) -> float:
    archive = event.archive if isinstance(event.archive, dict) else {}
    stored = archive.get('volume_ml')
    if stored in (None, ''):
        return 0.0
    try:
        return max(float(stored), 0.0)
    except _NUMBER_ERRORS:
        return 0.0


def _sleep_hours(event, *, now=None) -> float:
    archive = event.archive if isinstance(event.archive, dict) else {}
    raw = archive.get('duration_seconds')
    if raw not in (None, ''):
        try:
            return max(float(raw), 0) / 3600
        except _NUMBER_ERRORS:
            return 0.0
    if event.sleep_active:
        now = now or timezone.now()
        return max((now - event.occurred_at).total_seconds(), 0) / 3600
    ended = sleep_end(event)
    if ended is None or event.occurred_at is None:
        return 0.0
    return max((ended - event.occurred_at).total_seconds(), 0) / 3600
