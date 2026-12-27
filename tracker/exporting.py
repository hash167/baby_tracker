"""Household export. CSV follows the Nara columns this app already imports.

Names, notes, and row text stay in the file the member downloads. They are
not written to logs. Spreadsheet formula prefixes are escaped in CSV cells.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils import timezone

from tracker.feeds import display_totals
from tracker.models import BabyProfile, Event
from tracker.nara import NATIVE_KEY_PREFIX

COLUMNS = (
    'Type',
    'Profile Name',
    'Start Date/time',
    'Start Date/time (Epoch)',
    'End Date/time',
    'End Date/time (Epoch)',
    'Created By Caregiver',
    'Last Updated By Caregiver',
    'Note',
    'Time Zone',
    '_familyKey',
    '_profileKey',
    '_activityKey',
    '[Profile] Birth Date',
    '[Profile] Birth Date (Adjusted)',
    '[Profile] Sex',
    '[Profile] Type',
    '[Breastfeed] Start Side',
    '[Breastfeed] End Side',
    '[Breastfeed] Left Duration (Seconds)',
    '[Breastfeed] Right Duration (Seconds)',
    '[Bottle Feed] Type',
    '[Bottle Feed] Formula Name',
    '[Bottle Feed] Volume',
    '[Bottle Feed] Volume Unit',
    '[Bottle Feed] Breast Milk Volume',
    '[Bottle Feed] Breast Milk Volume Unit',
    '[Bottle Feed] Formula Volume',
    '[Bottle Feed] Formula Volume Unit',
    '[Pump] Left Volume',
    '[Pump] Left Volume Unit',
    '[Pump] Right Volume',
    '[Pump] Right Volume Unit',
    '[Pump] Total Volume',
    '[Pump] Total Volume Unit',
    '[Pump] Duration (Seconds)',
    '[Diaper] Type',
    '[Diaper] Dirty Color',
    '[Diaper] Dirty Texture',
    '[Diaper] Detail',
    '[Sleep] End Date/time',
    '[Sleep] Duration (Seconds)',
    '[Sleep] End Date/time (Epoch)',
    '[Baby First] Baby First',
    '[Growth] Weight',
    '[Growth] Weight Unit',
    '[Growth] Height',
    '[Growth] Height Unit',
    '[Growth] Head Size',
    '[Growth] Head Size Unit',
    '[Medical] Name',
    '[Medical] Dose',
    '[Medical] Dose Unit',
    '[Temperature] Value',
    '[Temperature] Unit',
    '[Photo] Filename',
    '[Solids] Foods',
    '[Solids] Amount',
    '[Solids] Reaction',
)

# Round-trip identifier, epoch, and numeric columns must not get a formula apostrophe.
UNESCAPED_COLUMNS = frozenset(
    {
        'Start Date/time (Epoch)',
        'End Date/time (Epoch)',
        '[Sleep] End Date/time (Epoch)',
        '_familyKey',
        '_profileKey',
        '_activityKey',
        '[Breastfeed] Left Duration (Seconds)',
        '[Breastfeed] Right Duration (Seconds)',
        '[Bottle Feed] Volume',
        '[Bottle Feed] Breast Milk Volume',
        '[Bottle Feed] Formula Volume',
        '[Pump] Left Volume',
        '[Pump] Right Volume',
        '[Pump] Total Volume',
        '[Pump] Duration (Seconds)',
        '[Sleep] Duration (Seconds)',
    }
)

TYPE_LABEL = {
    Event.Kind.FEED: 'Breastfeed',
    Event.Kind.BOTTLE: 'Bottle Feed',
    Event.Kind.PUMP: 'Pump',
    Event.Kind.DIAPER: 'Diaper',
    Event.Kind.SLEEP: 'Sleep',
    Event.Kind.SOLIDS: 'Solids',
    Event.Kind.BABY_FIRST: 'Baby First',
    Event.Kind.GROWTH: 'Growth',
    Event.Kind.MEDICAL: 'Medical',
}

DIAPER_LABEL = {
    Event.DiaperType.WET: 'Wet',
    Event.DiaperType.DIRTY: 'Dirty',
    Event.DiaperType.BOTH: 'Dirty Wet',
    Event.DiaperType.DRY: 'Dry',
}

BOTTLE_LABEL = {
    'breast_milk': 'Breast Milk',
    'formula': 'Formula',
    'mixed': 'Breast Milk Formula',
}

# Excel and similar tools treat a leading =, +, -, @, tab, or CR as a formula.
_FORMULA_MARKERS = frozenset('=+-@\t\r\n')
_PARSE_DATE_ERRORS = (TypeError, ValueError)
_NUMBER_ERRORS = (TypeError, ValueError, OverflowError)


def _needs_formula_escape(text: str) -> bool:
    if not text:
        return False
    body = text.lstrip("'")
    if not body:
        return False
    stripped = body.lstrip(' \t\r\n')
    return body[0] in _FORMULA_MARKERS or (
        bool(stripped) and stripped[0] in _FORMULA_MARKERS
    )


def csv_safe(value) -> str:
    """Prefix spreadsheet formula cells so a download cannot execute them."""
    if value is None:
        return ''
    text = str(value)
    if _needs_formula_escape(text):
        return f"'{text}"
    return text


def export_filename(household, suffix: str, *, now=None) -> str:
    now = now or timezone.now()
    day = now.astimezone(ZoneInfo(household.timezone)).date().isoformat()
    cleaned = suffix.replace('"', '').replace('\\', '/').rsplit('/', 1)[-1]
    if cleaned not in {'csv', 'json'}:
        cleaned = 'csv'
    return f'baby-tracker-export-{day}.{cleaned}'


def activity_key(event) -> str:
    if event.source_activity_id:
        return event.source_activity_id
    return f'{NATIVE_KEY_PREFIX}{event.pk}'


def _household_babies(household):
    return list(BabyProfile.objects.filter(household=household).order_by('created_at'))


def _household_events(household, babies, *, prefetch_segments=False):
    baby_ids = [baby.pk for baby in babies]
    queryset = (
        Event.objects.filter(household=household, baby_id__in=baby_ids)
        .select_related('baby', 'created_by', 'updated_by', 'attributed_to')
        .order_by('-occurred_at', '-recorded_at')
    )
    if prefetch_segments:
        queryset = queryset.prefetch_related('segments')
    return list(queryset)


def _export_babies(household, baby=None):
    if baby is None:
        return _household_babies(household)
    if baby.household_id != household.pk or baby.deleted_at is not None:
        return []
    return [baby]


def csv_for_household(household, *, baby=None) -> str:
    """Nara-style CSV. Pass `baby` to export only that baby's timeline."""
    zone = ZoneInfo(household.timezone)
    babies = _export_babies(household, baby)
    events = _household_events(household, babies, prefetch_segments=True)
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, extrasaction='ignore')
    writer.writeheader()
    family = f'bt-family-{household.pk}'
    for baby in babies:
        writer.writerow(_safe_row(_profile_row(baby, household, family)))
    for event in events:
        writer.writerow(_safe_row(_event_row(event, zone, family)))
    return buffer.getvalue()


def json_for_household(household, *, baby=None) -> str:
    """Structured export. No passwords, session keys, or secrets.

    Pass `baby` to export only that baby's timeline.
    """
    babies = _export_babies(household, baby)
    events = _household_events(household, babies)
    payload = {
        'exported_at': timezone.now().isoformat(),
        'household': {
            'id': str(household.pk),
            'timezone': household.timezone,
        },
        'babies': [_baby_payload(baby) for baby in babies],
        'events': [_event_payload(event) for event in events],
    }
    return json.dumps(payload, indent=2, sort_keys=True)


_KEY_COLUMNS = frozenset({'_familyKey', '_profileKey', '_activityKey'})
_PLAIN_NUMBER_RE = re.compile(r'^-?\d+(?:\.\d+)?$')
_SAFE_KEY_RE = re.compile(r'^[A-Za-z0-9_.:][A-Za-z0-9_.:-]*$')


def _safe_row(row: dict) -> dict:
    result = {}
    for key in COLUMNS:
        value = row.get(key, '')
        text = '' if value is None else str(value)
        if key in _KEY_COLUMNS and (not text or _SAFE_KEY_RE.fullmatch(text)):
            result[key] = text
        elif (
            key in UNESCAPED_COLUMNS
            and key not in _KEY_COLUMNS
            and (not text or _PLAIN_NUMBER_RE.fullmatch(text))
        ):
            result[key] = text
        else:
            result[key] = csv_safe(text)
    return result


def _profile_row(baby, household, family: str) -> dict:
    return {
        'Type': 'Profile',
        'Profile Name': baby.name,
        'Time Zone': household.timezone,
        '_familyKey': family,
        '_profileKey': f'bt-profile-{baby.pk}',
        '_activityKey': f'bt-profile-{baby.pk}',
    }


def _event_row(event, zone, family: str) -> dict:
    archive = event.archive or {}
    start_wall, start_epoch = _stamp(event.occurred_at, zone)
    end_at = _end_instant(event)
    end_wall, end_epoch = _stamp(end_at, zone)
    row = {
        'Type': _type_label(event, archive),
        'Profile Name': event.baby.name,
        'Start Date/time': start_wall,
        'Start Date/time (Epoch)': start_epoch,
        'End Date/time': end_wall,
        'End Date/time (Epoch)': end_epoch,
        'Created By Caregiver': _caregiver(event),
        'Last Updated By Caregiver': _username(event.updated_by),
        'Note': event.notes or '',
        'Time Zone': zone.key,
        '_familyKey': family,
        '_profileKey': f'bt-profile-{event.baby_id}',
        '_activityKey': activity_key(event),
        '[Photo] Filename': _photo(event),
    }
    kind = event.kind
    if kind == Event.Kind.FEED:
        left, right = display_totals(event)
        row['[Breastfeed] Start Side'] = _side_cell(event.start_side, event)
        row['[Breastfeed] End Side'] = _side_cell(event.end_side, event)
        row['[Breastfeed] Left Duration (Seconds)'] = _seconds(left)
        row['[Breastfeed] Right Duration (Seconds)'] = _seconds(right)
    elif kind == Event.Kind.BOTTLE:
        amount, unit = _bottle_volume(archive)
        bm_amount, bm_unit = _volume(archive, 'breast_milk', '')
        formula_amount, formula_unit = _volume(archive, 'formula', '')
        row['[Bottle Feed] Type'] = BOTTLE_LABEL.get(
            archive.get('bottle_type') or '', archive.get('bottle_type_raw') or ''
        )
        row['[Bottle Feed] Formula Name'] = archive.get('formula_name') or ''
        row['[Bottle Feed] Volume'] = amount
        row['[Bottle Feed] Volume Unit'] = unit
        row['[Bottle Feed] Breast Milk Volume'] = bm_amount
        row['[Bottle Feed] Breast Milk Volume Unit'] = bm_unit
        row['[Bottle Feed] Formula Volume'] = formula_amount
        row['[Bottle Feed] Formula Volume Unit'] = formula_unit
    elif kind == Event.Kind.PUMP:
        left_amount, left_unit = _volume(archive, 'left', 'left_ml')
        right_amount, right_unit = _volume(archive, 'right', 'right_ml')
        total_amount, total_unit = _volume(archive, 'total', 'volume_ml')
        row['[Pump] Left Volume'] = left_amount
        row['[Pump] Left Volume Unit'] = left_unit
        row['[Pump] Right Volume'] = right_amount
        row['[Pump] Right Volume Unit'] = right_unit
        row['[Pump] Total Volume'] = total_amount
        row['[Pump] Total Volume Unit'] = total_unit
        row['[Pump] Duration (Seconds)'] = _pump_duration(event, archive)
    elif kind == Event.Kind.DIAPER:
        row['[Diaper] Type'] = DIAPER_LABEL.get(event.diaper_type, '')
        row['[Diaper] Dirty Color'] = archive.get('dirty_color') or ''
        row['[Diaper] Dirty Texture'] = archive.get('dirty_texture') or ''
        row['[Diaper] Detail'] = _diaper_detail(archive)
    elif kind == Event.Kind.SLEEP:
        row['[Sleep] End Date/time'] = end_wall
        row['[Sleep] End Date/time (Epoch)'] = end_epoch
        row['[Sleep] Duration (Seconds)'] = _sleep_duration(event, end_at, archive)
    elif kind == Event.Kind.BABY_FIRST:
        row['[Baby First] Baby First'] = archive.get('milestone') or ''
    elif kind == Event.Kind.SOLIDS:
        row['[Solids] Foods'] = archive.get('foods') or ''
        row['[Solids] Amount'] = _cell(archive.get('amount'))
        row['[Solids] Reaction'] = archive.get('reaction') or ''
    elif kind == Event.Kind.GROWTH:
        row['[Growth] Weight'] = _cell(archive.get('weight'))
        row['[Growth] Weight Unit'] = archive.get('weight_unit') or ''
        row['[Growth] Height'] = _cell(archive.get('height'))
        row['[Growth] Height Unit'] = archive.get('height_unit') or ''
        row['[Growth] Head Size'] = _cell(archive.get('head'))
        row['[Growth] Head Size Unit'] = archive.get('head_unit') or ''
    elif kind == Event.Kind.MEDICAL:
        row['[Medical] Name'] = archive.get('name') or ''
        row['[Medical] Dose'] = _cell(archive.get('dose'))
        row['[Medical] Dose Unit'] = archive.get('dose_unit') or ''
        row['[Temperature] Value'] = _cell(archive.get('temperature'))
        row['[Temperature] Unit'] = archive.get('temperature_unit') or ''
    return row


def _cell(value) -> str:
    return '' if value in (None, '') else str(value)


def _event_payload(event) -> dict:
    return {
        'id': str(event.pk),
        'activity_key': activity_key(event),
        'baby_id': str(event.baby_id),
        'kind': event.kind,
        'diaper_type': event.diaper_type,
        'occurred_at': _iso(event.occurred_at),
        'recorded_at': _iso(event.recorded_at),
        'feed_state': event.feed_state,
        'feed_source': event.feed_source,
        'feed_ended_at': _iso(event.feed_ended_at),
        'left_seconds': event.left_seconds,
        'right_seconds': event.right_seconds,
        'start_side': event.start_side,
        'end_side': event.end_side,
        'sleep_active': event.sleep_active,
        'notes': event.notes,
        'archive': event.archive,
        'photo_names': event.photo_names,
        'attributed_name': event.attributed_name,
        'attributed_to_id': (
            str(event.attributed_to_id) if event.attributed_to_id else None
        ),
        'source_system': event.source_system,
        'source_activity_id': event.source_activity_id,
        'created_at': _iso(event.created_at),
        'updated_at': _iso(event.updated_at),
        'created_by': _username(event.created_by),
        'updated_by': _username(event.updated_by),
        'version': event.version,
    }


def _baby_payload(baby) -> dict:
    return {
        'id': str(baby.pk),
        'name': baby.name,
        'created_at': _iso(baby.created_at),
        'updated_at': _iso(baby.updated_at),
    }


def _type_label(event, archive) -> str:
    if event.kind == Event.Kind.UNKNOWN:
        return archive.get('original_type') or 'Unknown'
    return TYPE_LABEL.get(event.kind, event.kind)


def _caregiver(event) -> str:
    if event.attributed_name:
        return event.attributed_name
    return _username(event.created_by)


def _username(user) -> str:
    if user is None:
        return ''
    return user.get_username()


def _photo(event) -> str:
    names = event.photo_names or []
    if not names:
        return ''
    return str(names[0])


def _stamp(instant, zone):
    if instant is None:
        return '', ''
    local = instant.astimezone(zone)
    wall = local.strftime('%Y-%m-%d %H:%M:%S')
    epoch = str(int(instant.timestamp() * 1000))
    return wall, epoch


def _end_instant(event):
    if event.kind == Event.Kind.SLEEP:
        if event.sleep_active:
            return None
        raw = (event.archive or {}).get('ended_at') or ''
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(str(raw))
        except _PARSE_DATE_ERRORS:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed
    return event.feed_ended_at


def _seconds(value) -> str:
    if value is None:
        return ''
    return str(int(value))


def _side_cell(side: str, event) -> str:
    if not side:
        return ''
    if event.feed_source == Event.FeedSource.MANUAL:
        return f'{side}.nonTimer'
    return side


def _bottle_volume(archive):
    measured = archive.get('volume')
    if isinstance(measured, dict) and measured.get('amount') not in (None, ''):
        unit = measured.get('unit') or 'ml'
        return _plain_number(measured.get('amount')), unit
    ml = archive.get('volume_ml')
    if ml in (None, ''):
        return '', ''
    return _plain_number(ml), 'ml'


def _volume(archive, measured_key, ml_key):
    measured = archive.get(measured_key)
    if isinstance(measured, dict) and measured.get('amount') not in (None, ''):
        unit = measured.get('unit') or 'ml'
        return _plain_number(measured.get('amount')), unit
    if not ml_key:
        return '', ''
    ml = archive.get(ml_key)
    if ml in (None, ''):
        return '', ''
    return _plain_number(ml), 'ml'


def _plain_number(value) -> str:
    try:
        number = float(value)
    except _NUMBER_ERRORS:
        return '' if value is None else str(value)
    if not math.isfinite(number):
        return ''
    if number.is_integer():
        return str(int(number))
    return str(number)


def _safe_seconds(raw) -> str | None:
    try:
        number = float(raw)
    except _NUMBER_ERRORS:
        return None
    if not math.isfinite(number):
        return None
    return str(int(number))


def _pump_duration(event, archive) -> str:
    raw = archive.get('duration_seconds')
    if raw not in (None, ''):
        parsed = _safe_seconds(raw)
        if parsed is not None:
            return parsed
    left = event.left_seconds or 0
    right = event.right_seconds or 0
    total = archive.get('total_seconds')
    if total not in (None, ''):
        parsed = _safe_seconds(total)
        if parsed is not None:
            return parsed
    if left or right:
        return str(int(left) + int(right))
    return ''


def _sleep_duration(event, end_at, archive) -> str:
    raw = archive.get('duration_seconds')
    if raw not in (None, ''):
        parsed = _safe_seconds(raw)
        if parsed is not None:
            return parsed
    if end_at is None:
        return ''
    return str(max(int((end_at - event.occurred_at).total_seconds()), 0))


def _diaper_detail(archive) -> str:
    detail = (archive.get('detail') or '').strip()
    flags = []
    if archive.get('blowout'):
        flags.append('blowout')
    if archive.get('rash'):
        flags.append('rash')
    if not flags:
        return detail
    extra = ', '.join(flags)
    if detail:
        return f'{detail}; {extra}'
    return extra


def _iso(instant):
    if instant is None:
        return None
    return instant.isoformat()
