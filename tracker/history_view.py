"""Nara-style History helpers: 7-day calendar strip, 24h week grid, filters, and per-day summaries."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from tracker.activity import duration_label, ml_label
from tracker.days import local_day_bounds, zone_or_utc
from tracker.feeds import display_totals
from tracker.models import Event
from tracker.sleeps import sleep_end
from tracker.summary import HISTORY_FILTERS
from tracker.templatetags.care import diaper_detail, diaper_label
from tracker.trends import volume_ml

FILTER_CATEGORIES = (
    ('feed', 'Feed'),
    ('pump', 'Pump'),
    ('diaper', 'Diaper'),
    ('sleep', 'Sleep'),
)
FILTER_KEYS = frozenset(key for key, _label in FILTER_CATEGORIES)
WEEKDAY_SHORT = ('Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su')
MONTH_SHORT = (
    '',
    'Jan',
    'Feb',
    'Mar',
    'Apr',
    'May',
    'Jun',
    'Jul',
    'Aug',
    'Sep',
    'Oct',
    'Nov',
    'Dec',
)
GRID_HOURS = (
    (0, '12 AM', True),
    (3, '3', False),
    (6, '6 AM', True),
    (9, '9', False),
    (12, '12 PM', True),
    (15, '3', False),
    (18, '6 PM', True),
    (21, '9', False),
    (24, '12 AM', True),
)
_NUMBER_ERRORS = (TypeError, ValueError, OverflowError)


def parse_history_filters(query_params) -> tuple[list[str], bool]:
    """Parse multi-kind (`kinds` or legacy `kind`) and `notes=1` query params."""
    selected: list[str] = []
    raw_list: list[str] = []
    if hasattr(query_params, 'getlist'):
        raw_list.extend(query_params.getlist('kinds'))
    elif 'kinds' in query_params:
        raw_val = query_params['kinds']
        raw_list.extend(raw_val if isinstance(raw_val, list) else [raw_val])
    single = (query_params.get('kind') or '').strip()
    if single:
        raw_list.append(single)
    for item in raw_list:
        for part in str(item).split(','):
            cleaned = part.strip().lower()
            if cleaned in FILTER_KEYS and cleaned not in selected:
                selected.append(cleaned)
    notes_only = str(query_params.get('notes') or '').strip().lower() in (
        '1',
        'true',
        'on',
        'yes',
    )
    return selected, notes_only


def selected_event_kinds(categories: list[str]) -> tuple[str, ...] | None:
    if not categories:
        return None
    kinds: list[str] = []
    for cat in categories:
        for kind in HISTORY_FILTERS.get(cat, ()):
            if kind not in kinds:
                kinds.append(kind)
    return tuple(kinds) if kinds else None


def filter_count(categories: list[str], notes_only: bool) -> int:
    return len(categories) + (1 if notes_only else 0)


def filter_query_params(
    *,
    categories: list[str],
    notes_only: bool,
    extra: dict[str, str] | None = None,
) -> str:
    params: list[tuple[str, str]] = []
    if extra:
        for key, value in extra.items():
            if value != '':
                params.append((key, value))
    if len(categories) == 1:
        params.append(('kind', categories[0]))
    elif len(categories) > 1:
        for cat in categories:
            params.append(('kinds', cat))
    if notes_only:
        params.append(('notes', '1'))
    return urlencode(params)


def parse_date_param(raw: str | None) -> date | None:
    text = (raw or '').strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    if parsed.year < 2 or parsed.year > 9998:
        return None
    return parsed


def _visible(baby):
    return Event.objects.filter(
        baby=baby,
        household=baby.household,
        deleted_at__isnull=True,
    )


def _apply_filters(qs, *, categories: list[str], notes_only: bool):
    kinds = selected_event_kinds(categories)
    if kinds:
        qs = qs.filter(kind__in=kinds)
    if notes_only:
        qs = qs.exclude(Q(notes__isnull=True) | Q(notes=''))
    return qs


def _sleep_overlaps_window(event, window_start: datetime, window_end: datetime, now):
    if event.kind != Event.Kind.SLEEP or event.occurred_at is None:
        return False
    finished = now if event.sleep_active else sleep_end(event)
    if finished is None:
        return window_start <= event.occurred_at < window_end
    return event.occurred_at < window_end and finished > window_start


def _events_for_window(
    baby,
    window_start: datetime,
    window_end: datetime,
    *,
    categories: list[str],
    notes_only: bool,
    now: datetime,
) -> list:
    if baby is None:
        return []
    base = _apply_filters(_visible(baby), categories=categories, notes_only=notes_only)
    events = list(
        base.filter(occurred_at__gte=window_start, occurred_at__lt=window_end)
        .select_related('created_by')
        .prefetch_related('segments')
        .order_by('occurred_at', 'recorded_at')
    )
    seen = {event.pk for event in events}
    want_sleep = not categories or 'sleep' in categories
    if want_sleep:
        earlier_sleeps = _apply_filters(
            _visible(baby).filter(
                kind=Event.Kind.SLEEP,
                occurred_at__lt=window_start,
            ),
            categories=['sleep'],
            notes_only=notes_only,
        ).order_by('-occurred_at', '-recorded_at')[:20]
        for sleep in earlier_sleeps:
            if sleep.pk in seen:
                continue
            if _sleep_overlaps_window(sleep, window_start, window_end, now):
                seen.add(sleep.pk)
                events.append(sleep)
    events.sort(key=lambda item: (item.occurred_at, item.recorded_at))
    return events


def week_days(end_day: date) -> list[date]:
    """Seven consecutive local dates ending on `end_day`."""
    return [end_day - timedelta(days=offset) for offset in range(6, -1, -1)]


def anchor_week_end(
    today: date,
    requested_week: date | None,
    selected_day: date | None,
) -> date:
    """Resolve the 7-day strip's end date, keeping selected_day visible and <= today."""
    week_end = min(today, requested_week) if requested_week is not None else today
    if selected_day is not None:
        if selected_day > week_end or selected_day < week_end - timedelta(days=6):
            week_end = min(today, selected_day + timedelta(days=3))
            if selected_day > week_end:
                week_end = selected_day
    return week_end


def build_week_strip(
    *,
    today: date,
    week_end: date,
    selected_day: date | None,
    categories: list[str],
    notes_only: bool,
) -> dict:
    base_path = reverse('history')
    days = week_days(week_end)
    prev_end = week_end - timedelta(days=7)
    next_end = min(today, week_end + timedelta(days=7))
    has_next = week_end < today
    items = []
    prev_month = None
    for current in days:
        show_month = prev_month is None or current.month != prev_month
        prev_month = current.month
        iso = current.isoformat()
        is_selected = selected_day == current
        if is_selected:
            qs = filter_query_params(
                categories=categories,
                notes_only=notes_only,
                extra={'view': 'week', 'week': week_end.isoformat()},
            )
        else:
            qs = filter_query_params(
                categories=categories,
                notes_only=notes_only,
                extra={'day': iso, 'week': week_end.isoformat()},
            )
        items.append(
            {
                'date': current,
                'iso': iso,
                'weekday': WEEKDAY_SHORT[current.weekday()],
                'day_num': current.day,
                'month': MONTH_SHORT[current.month] if show_month else '',
                'selected': is_selected,
                'is_today': current == today,
                'url': f'{base_path}?{qs}' if qs else base_path,
            }
        )
    prev_extra = {'week': prev_end.isoformat()}
    next_extra = {'week': next_end.isoformat()}
    if selected_day is not None:
        prev_extra['day'] = (selected_day - timedelta(days=7)).isoformat()
        next_day = min(today, selected_day + timedelta(days=7))
        next_extra['day'] = next_day.isoformat()
    else:
        prev_extra['view'] = 'week'
        next_extra['view'] = 'week'
    prev_qs = filter_query_params(
        categories=categories, notes_only=notes_only, extra=prev_extra
    )
    next_qs = filter_query_params(
        categories=categories, notes_only=notes_only, extra=next_extra
    )
    week_qs = filter_query_params(
        categories=categories,
        notes_only=notes_only,
        extra={'view': 'week', 'week': week_end.isoformat()},
    )
    return {
        'days': items,
        'week_end': week_end,
        'prev_url': f'{base_path}?{prev_qs}',
        'next_url': f'{base_path}?{next_qs}' if has_next else '',
        'week_url': f'{base_path}?{week_qs}',
        'has_next': has_next,
    }


def _category_for_event(event) -> str:
    if event.kind in (Event.Kind.FEED, Event.Kind.BOTTLE, Event.Kind.SOLIDS):
        return 'feed'
    if event.kind == Event.Kind.PUMP:
        return 'pump'
    if event.kind == Event.Kind.DIAPER:
        return 'diaper'
    if event.kind == Event.Kind.SLEEP:
        return 'sleep'
    return 'other'


def _clock_compact(instant: datetime, zone) -> str:
    local = instant.astimezone(zone)
    hour = local.hour % 12 or 12
    suffix = 'am' if local.hour < 12 else 'pm'
    return f'{hour}:{local.minute:02d}{suffix}'


def _safe_ml(event) -> float:
    try:
        val = volume_ml(event.archive or {})
    except _NUMBER_ERRORS:
        return 0.0
    if val is None or not math.isfinite(val) or val < 0:
        return 0.0
    return float(val)


def _event_duration_seconds(event, *, now: datetime) -> int:
    if event.kind == Event.Kind.SLEEP:
        finished = now if event.sleep_active else sleep_end(event)
        if finished is None or event.occurred_at is None:
            return 0
        return max(0, int((finished - event.occurred_at).total_seconds()))
    if event.kind == Event.Kind.FEED:
        left, right = display_totals(event, now=now)
        return max(0, int(left or 0) + int(right or 0))
    if event.kind == Event.Kind.PUMP:
        archive = event.archive if isinstance(event.archive, dict) else {}
        raw = archive.get('duration_seconds')
        if raw not in (None, ''):
            try:
                val = float(raw)
                if math.isfinite(val) and val > 0:
                    return int(round(val))
            except _NUMBER_ERRORS:
                pass
        return max(0, int(event.left_seconds or 0) + int(event.right_seconds or 0))
    return 0


def _bottle_subtitle(event) -> str:
    archive = event.archive if isinstance(event.archive, dict) else {}
    kind = (archive.get('bottle_type') or '').strip().lower()
    if kind == 'formula':
        return 'Formula'
    if kind == 'mixed':
        return 'Mixed'
    return 'Breast milk'


def build_week_grid(
    baby,
    *,
    week_end: date,
    categories: list[str],
    notes_only: bool,
    now: datetime | None = None,
) -> dict:
    """Build 7-column x 24-hour visual timeline blocks for the History week grid."""
    now = now or timezone.now()
    days = week_days(week_end)
    if baby is None:
        return {
            'hours': GRID_HOURS,
            'columns': [{'date': d, 'iso': d.isoformat(), 'blocks': []} for d in days],
        }
    zone_key = zone_or_utc(baby.household.timezone).key
    zone = zone_or_utc(zone_key)
    window_start, _ = local_day_bounds(days[0], zone_key)
    _, window_end = local_day_bounds(days[-1], zone_key)
    events = _events_for_window(
        baby,
        window_start,
        window_end,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    columns = []
    for current in days:
        day_start, day_end = local_day_bounds(current, zone_key)
        day_seconds = max((day_end - day_start).total_seconds(), 1.0)
        blocks = []
        for event in events:
            if event.occurred_at is None:
                continue
            ev_start = event.occurred_at
            duration_s = _event_duration_seconds(event, now=now)
            if event.kind == Event.Kind.SLEEP:
                ev_end = now if event.sleep_active else sleep_end(event)
                if ev_end is None or ev_end <= ev_start:
                    ev_end = ev_start + timedelta(seconds=1)
            elif duration_s > 0:
                ev_end = ev_start + timedelta(seconds=duration_s)
            else:
                ev_end = ev_start + timedelta(seconds=1)
            if ev_end <= day_start or ev_start >= day_end:
                continue
            clipped_start = max(ev_start, day_start)
            clipped_end = min(ev_end, day_end)
            top_pct = (clipped_start - day_start).total_seconds() / day_seconds * 100.0
            height_pct = (
                (clipped_end - clipped_start).total_seconds() / day_seconds * 100.0
            )
            height_pct = max(height_pct, 1.5)
            if top_pct + height_pct > 100.0:
                top_pct = max(0.0, 100.0 - height_pct)
            cat = _category_for_event(event)
            blocks.append(
                {
                    'pk': str(event.pk),
                    'category': cat,
                    'top_pct': f'{top_pct:.2f}',
                    'height_pct': f'{height_pct:.2f}',
                    'title': f'{_clock_compact(ev_start, zone)} {event.get_kind_display()}',
                }
            )
        day_qs = filter_query_params(
            categories=categories,
            notes_only=notes_only,
            extra={'day': current.isoformat(), 'week': week_end.isoformat()},
        )
        base_path = reverse('history')
        columns.append(
            {
                'date': current,
                'iso': current.isoformat(),
                'day_url': f'{base_path}?{day_qs}',
                'blocks': blocks,
            }
        )
    return {
        'hours': GRID_HOURS,
        'columns': columns,
    }


def _sheet_attrs(event) -> dict:
    pk = str(event.pk)
    if event.kind == Event.Kind.SLEEP:
        return {'opener': 'sleep', 'id': pk, 'feed_kind': ''}
    if event.kind == Event.Kind.PUMP:
        return {'opener': 'pump', 'id': pk, 'feed_kind': ''}
    if event.kind == Event.Kind.DIAPER:
        return {'opener': 'diaper', 'id': pk, 'feed_kind': ''}
    if event.kind == Event.Kind.BOTTLE:
        return {'opener': 'feed', 'id': pk, 'feed_kind': 'bottle'}
    if event.kind == Event.Kind.SOLIDS:
        return {'opener': 'feed', 'id': pk, 'feed_kind': 'solids'}
    if event.kind == Event.Kind.FEED:
        return {'opener': 'feed', 'id': pk, 'feed_kind': 'breast'}
    return {'opener': '', 'id': pk, 'feed_kind': ''}


def _clipped_sleep_seconds(
    event, *, day_start: datetime, day_end: datetime, now: datetime
) -> int:
    if event.occurred_at is None:
        return 0
    finished = now if event.sleep_active else sleep_end(event)
    if finished is None:
        return 0
    clipped_start = max(event.occurred_at, day_start)
    clipped_end = min(finished, day_end)
    return max(0, int((clipped_end - clipped_start).total_seconds()))


def build_day_detail(
    baby,
    day: date,
    *,
    categories: list[str],
    notes_only: bool,
    now: datetime | None = None,
) -> dict:
    """Build Nara-style per-day summary cards and chronological timeline rows."""
    now = now or timezone.now()
    if baby is None:
        return {'cards': [], 'rows': [], 'events': []}
    zone_key = zone_or_utc(baby.household.timezone).key
    zone = zone_or_utc(zone_key)
    day_start, day_end = local_day_bounds(day, zone_key)
    events = _events_for_window(
        baby,
        day_start,
        day_end,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )

    breast = [e for e in events if e.kind == Event.Kind.FEED]
    bottles = [e for e in events if e.kind == Event.Kind.BOTTLE]
    solids = [e for e in events if e.kind == Event.Kind.SOLIDS]
    pumps = [e for e in events if e.kind == Event.Kind.PUMP]
    diapers = [e for e in events if e.kind == Event.Kind.DIAPER]
    sleeps = [e for e in events if e.kind == Event.Kind.SLEEP]

    want_feed = not categories or 'feed' in categories
    want_pump = not categories or 'pump' in categories
    want_diaper = not categories or 'diaper' in categories
    want_sleep = not categories or 'sleep' in categories
    explicit = bool(categories)

    cards: list[dict] = []
    if want_feed and (breast or (explicit and not bottles and not solids)):
        left_s = 0
        right_s = 0
        for ev in breast:
            ev_l, ev_r = display_totals(ev, now=now)
            left_s += max(0, int(ev_l or 0))
            right_s += max(0, int(ev_r or 0))
        cards.append(
            {
                'kind': 'breast',
                'tone': 'feed',
                'icon': 'breast',
                'title': 'Breastfeed',
                'count': len(breast),
                'lines': [
                    f'{duration_label(left_s + right_s)} total',
                    f'{duration_label(left_s)} left',
                    f'{duration_label(right_s)} right',
                ],
            }
        )
    if want_feed and (bottles or (explicit and not breast and not solids)):
        total_ml = 0.0
        breast_ml = 0.0
        formula_ml = 0.0
        for ev in bottles:
            amt = _safe_ml(ev)
            total_ml += amt
            btype = ((ev.archive or {}).get('bottle_type') or '').strip().lower()
            if btype == 'formula':
                formula_ml += amt
            elif btype == 'mixed':
                breast_ml += amt / 2
                formula_ml += amt / 2
            else:
                breast_ml += amt
        cards.append(
            {
                'kind': 'bottle',
                'tone': 'bottle',
                'icon': 'bottle',
                'title': 'Bottle Feed',
                'count': len(bottles),
                'lines': [
                    f'{ml_label(total_ml)} total',
                    f'{ml_label(breast_ml)} breast milk',
                    f'{ml_label(formula_ml)} formula',
                ],
            }
        )
    if want_feed and solids:
        noun = 'meal' if len(solids) == 1 else 'meals'
        cards.append(
            {
                'kind': 'solids',
                'tone': 'feed',
                'icon': 'bottle',
                'title': 'Solids',
                'count': len(solids),
                'lines': [f'{len(solids)} {noun}'],
            }
        )
    if want_pump and (pumps or explicit):
        pump_total_ml = sum(_safe_ml(ev) for ev in pumps)
        cards.append(
            {
                'kind': 'pump',
                'tone': 'pump',
                'icon': 'pump',
                'title': 'Pump',
                'count': len(pumps),
                'lines': [f'{ml_label(pump_total_ml)} total'],
            }
        )
    if want_diaper and (diapers or explicit):
        wet_n = sum(
            1
            for ev in diapers
            if ev.diaper_type in (Event.DiaperType.WET, Event.DiaperType.BOTH)
        )
        dirty_n = sum(
            1
            for ev in diapers
            if ev.diaper_type in (Event.DiaperType.DIRTY, Event.DiaperType.BOTH)
        )
        dry_n = sum(1 for ev in diapers if ev.diaper_type == Event.DiaperType.DRY)
        lines = [f'{wet_n} wet', f'{dirty_n} dirty']
        if dry_n:
            lines.append(f'{dry_n} dry')
        cards.append(
            {
                'kind': 'diaper',
                'tone': 'diaper',
                'icon': 'diaper',
                'title': 'Diaper',
                'count': len(diapers),
                'lines': lines,
            }
        )
    if want_sleep and (sleeps or explicit):
        sleep_s = sum(
            _clipped_sleep_seconds(ev, day_start=day_start, day_end=day_end, now=now)
            for ev in sleeps
        )
        cards.append(
            {
                'kind': 'sleep',
                'tone': 'sleep',
                'icon': 'sleep',
                'title': 'Sleep',
                'count': len(sleeps),
                'lines': [f'{duration_label(sleep_s)} total sleep'],
            }
        )

    rows: list[dict] = []
    bar_peaks: dict[str, float] = {
        'pump': 0.0,
        'bottle': 0.0,
        'breast': 0.0,
        'sleep': 0.0,
    }
    for ev in events:
        if ev.kind == Event.Kind.PUMP:
            bar_peaks['pump'] = max(bar_peaks['pump'], _safe_ml(ev))
        elif ev.kind == Event.Kind.BOTTLE:
            bar_peaks['bottle'] = max(bar_peaks['bottle'], _safe_ml(ev))
        elif ev.kind == Event.Kind.FEED:
            bar_peaks['breast'] = max(
                bar_peaks['breast'], float(_event_duration_seconds(ev, now=now))
            )
        elif ev.kind == Event.Kind.SLEEP:
            bar_peaks['sleep'] = max(
                bar_peaks['sleep'], float(_event_duration_seconds(ev, now=now))
            )

    for ev in events:
        clock_text = _clock_compact(ev.occurred_at, zone)
        sheet = _sheet_attrs(ev)
        row: dict = {
            'pk': str(ev.pk),
            'kind': ev.kind,
            'icon': 'breast',
            'tone': 'feed',
            'primary': clock_text,
            'secondary': '',
            'detail': '',
            'bar_pct': None,
            'metric': '',
            'notes': ev.notes or '',
            'sheet': sheet,
            'event': ev,
        }
        if ev.kind == Event.Kind.PUMP:
            amt = _safe_ml(ev)
            dur = _event_duration_seconds(ev, now=now)
            row['icon'] = 'pump'
            row['tone'] = 'pump'
            row['metric'] = ml_label(amt) if amt > 0 else duration_label(dur)
            peak = bar_peaks['pump'] or 1.0
            if amt > 0:
                row['bar_pct'] = max(6, round(100 * amt / peak))
        elif ev.kind == Event.Kind.BOTTLE:
            amt = _safe_ml(ev)
            row['icon'] = 'bottle'
            row['tone'] = 'feed'
            row['secondary'] = _bottle_subtitle(ev)
            row['metric'] = ml_label(amt) if amt > 0 else ''
            peak = bar_peaks['bottle'] or 1.0
            if amt > 0:
                row['bar_pct'] = max(6, round(100 * amt / peak))
        elif ev.kind == Event.Kind.FEED:
            dur = _event_duration_seconds(ev, now=now)
            row['icon'] = 'breast'
            row['tone'] = 'feed'
            row['metric'] = duration_label(dur)
            peak = bar_peaks['breast'] or 1.0
            if dur > 0:
                row['bar_pct'] = max(6, round(100 * dur / peak))
        elif ev.kind == Event.Kind.SOLIDS:
            archive = ev.archive if isinstance(ev.archive, dict) else {}
            foods = (archive.get('foods') or '').strip()
            amount = (archive.get('amount') or '').strip()
            row['icon'] = 'bottle'
            row['tone'] = 'feed'
            row['secondary'] = 'Solids'
            row['detail'] = ' · '.join(part for part in (foods, amount) if part)
        elif ev.kind == Event.Kind.DIAPER:
            row['icon'] = 'diaper'
            row['tone'] = 'diaper'
            label = diaper_label(ev.diaper_type or '')
            if ev.diaper_type == Event.DiaperType.BOTH:
                label = 'Mix'
            row['secondary'] = label
            row['detail'] = diaper_detail(ev)
        elif ev.kind == Event.Kind.SLEEP:
            ended = now if ev.sleep_active else sleep_end(ev)
            dur = _event_duration_seconds(ev, now=now)
            row['icon'] = 'sleep'
            row['tone'] = 'sleep'
            if ev.sleep_active:
                row['primary'] = f'{clock_text}–now'
            elif ended is not None:
                row['primary'] = f'{clock_text}–{_clock_compact(ended, zone)}'
            row['metric'] = duration_label(dur)
            peak = bar_peaks['sleep'] or 1.0
            if dur > 0:
                row['bar_pct'] = max(8, round(100 * dur / peak))
        else:
            row['icon'] = 'diaper'
            row['tone'] = 'other'
            row['secondary'] = ev.get_kind_display()
        rows.append(row)

    return {
        'cards': cards,
        'rows': rows,
        'events': events,
    }
