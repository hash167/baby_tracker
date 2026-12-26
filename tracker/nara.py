"""Nara Baby CSV parser, staging, commit, and rollback.

Fixtures in tests are synthetic. This module does not log row contents.
Real exports stay out of the repository.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.utils import IntegrityError
from django.utils import timezone as dj_timezone

from tracker.audit import diff_snapshots, snapshot
from tracker.exceptions import DeletedRecord, VersionConflict
from tracker.extra_models import ImportBatch, ImportLink, ImportRow, Membership
from tracker.models import AuditEntry, Event

_BACKFILL_ERRORS = (ValidationError, IntegrityError, DeletedRecord)

# Rows per INSERT/UPDATE. A few hundred imported events stay one or two statements.
BULK_BATCH = 500
# These foreign keys are the locked batch, its baby, and the commit actor.
# Checking each one per row would be one query per field per row.
BULK_CLEAN_EXCLUDE = frozenset(
    {
        'household',
        'baby',
        'created_by',
        'updated_by',
        'import_batch',
        'attributed_to',
    }
)
DECISIONS = frozenset({'keep', 'apply', 'pending'})
EVENT_UPDATE_FIELDS = (
    'household',
    'baby',
    'kind',
    'occurred_at',
    'notes',
    'diaper_type',
    'feed_state',
    'feed_source',
    'feed_ended_at',
    'left_seconds',
    'right_seconds',
    'start_side',
    'end_side',
    'totals_overridden',
    'attributed_name',
    'attributed_to',
    'import_batch',
    'import_fingerprint',
    'photo_names',
    'archive',
    'sleep_active',
    'source_system',
    'source_activity_id',
    'deleted_at',
    'version',
    'updated_at',
    'updated_by',
)

logger = logging.getLogger(__name__)

SOURCE = 'nara'
EPOCH_TOLERANCE_SECONDS = 90

SHARED_COLUMNS = (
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
)

DIAPER_STATUS = {
    'wet': Event.DiaperType.WET,
    'pee': Event.DiaperType.WET,
    'dirty': Event.DiaperType.DIRTY,
    'poop': Event.DiaperType.DIRTY,
    'mixed': Event.DiaperType.BOTH,
    'both': Event.DiaperType.BOTH,
    'wet and dirty': Event.DiaperType.BOTH,
    'dirty wet': Event.DiaperType.BOTH,
    'dry': Event.DiaperType.DRY,
}

BOTTLE_TYPES = {
    'breast milk': 'breast_milk',
    'formula': 'formula',
    'breast milk formula': 'mixed',
}

ML_PER_FLOZ = 29.5735295625

RECORD_KIND = {
    'breastfeed': Event.Kind.FEED,
    'bottle feed': Event.Kind.BOTTLE,
    'pump': Event.Kind.PUMP,
    'diaper': Event.Kind.DIAPER,
    'sleep': Event.Kind.SLEEP,
    'baby first': Event.Kind.BABY_FIRST,
    'solids': Event.Kind.SOLIDS,
    'growth': Event.Kind.GROWTH,
    'medical': Event.Kind.MEDICAL,
    'medicine': Event.Kind.MEDICAL,
    'temperature': Event.Kind.MEDICAL,
    'profile': 'profile',
}


class RollbackNeedsDecision(ValidationError):
    def __init__(self, events):
        self.events = list(events)
        super().__init__('Some imported records were edited later.')


@dataclass
class ParsedRow:
    row_number: int
    record_type: str = ''
    activity_id: str = ''
    classification: str = ImportRow.Classification.OK
    warnings: list = field(default_factory=list)
    mapped: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def warn(self, code: str, **detail) -> None:
        self.warnings.append({'code': code, **detail})
        if self.classification != ImportRow.Classification.ERROR:
            self.classification = ImportRow.Classification.WARNING

    def fail(self, code: str) -> None:
        self.warnings.append({'code': code})
        self.classification = ImportRow.Classification.ERROR


def parse_csv(stream) -> list[ParsedRow]:
    """Parse a text stream. Malformed rows keep their number, not their text."""
    reader = csv.DictReader(stream, strict=True)
    rows: list[ParsedRow] = []
    number = 1
    while True:
        try:
            raw = next(reader)
        except StopIteration:
            break
        except csv.Error:
            number += 1
            logger.warning('import row %s malformed (%s)', number, 'csv.Error')
            broken = ParsedRow(row_number=number)
            broken.fail('malformed')
            broken.warnings[-1]['truncated'] = True
            broken.mapped['truncated'] = True
            rows.append(broken)
            if len(rows) > settings.IMPORT_MAX_ROWS:
                raise ValidationError('This CSV has too many rows to import.') from None
            break
        number += 1
        if raw and None in raw:
            broken = ParsedRow(row_number=number)
            broken.fail('malformed')
            rows.append(broken)
            if len(rows) > settings.IMPORT_MAX_ROWS:
                raise ValidationError('This CSV has too many rows to import.')
            continue
        rows.append(_parse_raw(number, raw or {}))
        if len(rows) > settings.IMPORT_MAX_ROWS:
            raise ValidationError('This CSV has too many rows to import.')
    return rows


_FORMULA_MARKERS = frozenset('=+-@\t\r\n')


def _unescape_csv_cell(value: str) -> str:
    """Drop one leading apostrophe that export adds before a formula-like cell."""
    if len(value) < 2 or value[0] != "'":
        return value
    rest = value[1:]
    body = rest.lstrip("'")
    if not body:
        return value
    stripped = body.lstrip(' \t\r\n')
    if body[0] in _FORMULA_MARKERS or (
        bool(stripped) and stripped[0] in _FORMULA_MARKERS
    ):
        return rest
    return value


def _parse_raw(number: int, raw: dict) -> ParsedRow:
    stripped = {
        (key or '').lstrip('\ufeff').strip(): (
            '' if value is None else str(value).strip()
        )
        for key, value in raw.items()
        if key is not None
    }
    if stripped.get('_familyKey', '').startswith('bt-family-'):
        cleaned = {key: _unescape_csv_cell(value) for key, value in stripped.items()}
    else:
        cleaned = stripped
    row = ParsedRow(row_number=number, raw=cleaned)
    record_type = cleaned.get('Type', '')
    row.record_type = record_type
    row.activity_id = cleaned.get('_activityKey', '')
    if not record_type:
        row.fail('missing_type')
        return row
    kind = RECORD_KIND.get(record_type.strip().lower())
    if kind is None:
        row.mapped = {
            'kind': Event.Kind.UNKNOWN,
            'original_type': record_type,
            'note': cleaned.get('Note', ''),
            'caregiver_name': cleaned.get('Created By Caregiver', ''),
            'photo_names': _photos(cleaned),
            'archive': {
                'original_type': record_type,
                **{
                    key: value
                    for key, value in cleaned.items()
                    if key.startswith('[') and value
                },
            },
        }
        row.warn('unknown_type')
        _warn_text_limits(row)
        if not row.activity_id:
            row.fail('missing_activity_id')
            return row
        _attach_times(row, cleaned)
        row.mapped['fingerprint'] = fingerprint(row.mapped)
        return row
    if kind == 'profile':
        row.mapped = {
            'kind': 'profile',
            'profile_name': cleaned.get('Profile Name', ''),
            'birth_date': cleaned.get('[Profile] Birth Date', ''),
            'birth_date_adjusted': cleaned.get('[Profile] Birth Date (Adjusted)', ''),
            'sex': cleaned.get('[Profile] Sex', ''),
            'profile_type': cleaned.get('[Profile] Type', ''),
        }
        return row
    if not row.activity_id:
        row.fail('missing_activity_id')
        return row
    row.mapped = {
        'kind': kind,
        'note': cleaned.get('Note', ''),
        'caregiver_name': cleaned.get('Created By Caregiver', ''),
        'editor_name': cleaned.get('Last Updated By Caregiver', ''),
        'photo_names': _photos(cleaned),
        'profile_name': cleaned.get('Profile Name', ''),
    }
    _warn_text_limits(row)
    _attach_times(row, cleaned)
    if kind == Event.Kind.FEED:
        _breastfeed(row, cleaned)
    elif kind == Event.Kind.BOTTLE:
        _bottle(row, cleaned)
    elif kind == Event.Kind.PUMP:
        _pump(row, cleaned)
    elif kind == Event.Kind.DIAPER:
        _diaper(row, cleaned)
    elif kind == Event.Kind.SLEEP:
        _sleep(row, cleaned)
    elif kind == Event.Kind.GROWTH:
        _growth(row, cleaned)
    elif kind == Event.Kind.MEDICAL:
        _medical(row, cleaned)
    elif kind == Event.Kind.BABY_FIRST:
        _baby_first(row, cleaned)
    elif kind == Event.Kind.SOLIDS:
        _solids(row, cleaned)
    row.mapped['fingerprint'] = fingerprint(row.mapped)
    return row


def _warn_text_limits(row: ParsedRow) -> None:
    if len(row.mapped.get('note') or '') > 2000:
        row.warn('note_truncated', limit=2000)
    if len(row.mapped.get('caregiver_name') or '') > 200:
        row.warn('caregiver_name_truncated', limit=200)


def _photos(cleaned: dict) -> list[str]:
    name = cleaned.get('[Photo] Filename', '')
    if not name:
        return []
    return [name]


_ZONE_ERRORS = (ZoneInfoNotFoundError, ValueError)
_TIME_ERRORS = (OverflowError, OSError, ValueError)


def _attach_times(row: ParsedRow, cleaned: dict) -> None:
    zone_name = cleaned.get('Time Zone') or 'UTC'
    try:
        zone = ZoneInfo(zone_name)
    except _ZONE_ERRORS:
        row.warn('unknown_timezone', zone=zone_name)
        zone = ZoneInfo('UTC')
        zone_name = 'UTC'
    row.mapped['timezone'] = zone_name
    readable = _wall_time(
        row,
        cleaned.get('Start Date/time', ''),
        zone,
        'start',
    )
    epoch = _epoch(cleaned.get('Start Date/time (Epoch)', ''))
    _compare_clocks(row, readable, epoch, 'start')
    chosen = _choose_instant(readable, epoch)
    if chosen is None and row.mapped.get('kind') != 'profile':
        row.fail('missing_start')
        return
    if chosen is not None:
        row.mapped['occurred_at'] = chosen.astimezone(timezone.utc).isoformat()
    end_readable = _wall_time(
        row,
        cleaned.get('End Date/time', ''),
        zone,
        'end',
    )
    end_epoch = _epoch(cleaned.get('End Date/time (Epoch)', ''))
    if end_readable or end_epoch:
        _compare_clocks(row, end_readable, end_epoch, 'end')
        end_chosen = _choose_instant(end_readable, end_epoch)
        if end_chosen is not None:
            row.mapped['ended_at'] = end_chosen.astimezone(timezone.utc).isoformat()


def _wall_time(row: ParsedRow, text: str, zone: ZoneInfo, label: str):
    if not text:
        return None
    parsed = None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M:%S'):
        try:
            parsed = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        row.warn('unparsed_time', label=label)
        return None
    first = parsed.replace(tzinfo=zone, fold=0)
    second = parsed.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        row.warn(
            'ambiguous_time',
            label=label,
            first=first.astimezone(timezone.utc).isoformat(),
            second=second.astimezone(timezone.utc).isoformat(),
        )
    try:
        back = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        used = first.astimezone(timezone.utc).isoformat()
    except _TIME_ERRORS:
        row.warn('unparsed_time', label=label)
        return None
    if back != parsed:
        row.warn(
            'nonexistent_time',
            label=label,
            wall=text,
            used=used,
        )
    return first


def _epoch(text: str):
    if text == '':
        return None
    try:
        millis = int(text)
        return datetime.fromtimestamp(millis / 1000, tz=timezone.utc)
    except _TIME_ERRORS:
        return 'invalid'


def _compare_clocks(row, readable, epoch, label: str) -> None:
    if epoch == 'invalid':
        row.warn('invalid_epoch', label=label)
        return
    if readable is None or epoch is None:
        return
    delta = abs((readable - epoch).total_seconds())
    if delta > EPOCH_TOLERANCE_SECONDS:
        row.warn(
            'epoch_mismatch',
            label=label,
            readable=readable.astimezone(timezone.utc).isoformat(),
            epoch=epoch.isoformat(),
        )


def _choose_instant(readable, epoch):
    if epoch == 'invalid':
        epoch = None
    if epoch is not None:
        return epoch
    return readable


def _duration(row: ParsedRow, raw: str, unit: str, label: str):
    if raw == '':
        return None
    try:
        number = float(raw)
    except ValueError:
        row.warn('bad_duration', label=label)
        return None
    if not math.isfinite(number):
        row.warn('bad_duration', label=label)
        return None
    if number < 0:
        row.warn('negative_duration', label=label)
        return None
    normalized = unit.strip().lower()
    if normalized in {'s', 'sec', 'secs', 'second', 'seconds'}:
        seconds = int(round(number))
    elif normalized in {'m', 'min', 'mins', 'minute', 'minutes'}:
        seconds = int(round(number * 60))
    elif normalized in {'ms', 'millisecond', 'milliseconds'}:
        seconds = int(round(number / 1000))
    else:
        row.warn('missing_or_unknown_unit', label=label, unit=unit or '')
        return None
    return seconds


def _strip_nontimer(value: str) -> tuple[str, bool]:
    text = value.strip()
    if text.lower().endswith('.nontimer'):
        return text[: -len('.nontimer')].strip(), True
    return text, False


def _breast_duration(row: ParsedRow, cleaned: dict, side: str):
    """Integer seconds column, or the older duration-plus-unit columns."""
    seconds = cleaned.get(f'[Breastfeed] {side} Duration (Seconds)', '')
    if seconds != '':
        return _duration(row, seconds, 's', side.lower())
    unit = cleaned.get('[Breastfeed] Duration Unit', '')
    return _duration(
        row,
        cleaned.get(f'[Breastfeed] {side} Duration', ''),
        unit,
        side.lower(),
    )


def _breastfeed(row: ParsedRow, cleaned: dict) -> None:
    row.mapped['left_seconds'] = _breast_duration(row, cleaned, 'Left')
    row.mapped['right_seconds'] = _breast_duration(row, cleaned, 'Right')
    start_raw = cleaned.get('[Breastfeed] Begin Side', '') or cleaned.get(
        '[Breastfeed] Start Side', ''
    )
    end_raw = cleaned.get('[Breastfeed] End Side', '')
    start_text, start_manual = _strip_nontimer(start_raw)
    end_text, end_manual = _strip_nontimer(end_raw)
    start = _side(start_text)
    end = _side(end_text)
    if start_raw and start is None:
        row.warn('unknown_side', label='start')
    if end_raw and end is None:
        row.warn('unknown_side', label='end')
    row.mapped['start_side'] = start or ''
    row.mapped['end_side'] = end or ''
    if start_manual or end_manual:
        row.mapped['manual_entry'] = True


def _side(value: str) -> str | None:
    lowered = value.strip().lower()
    if lowered in {'l', 'left'}:
        return Event.Side.LEFT
    if lowered in {'r', 'right'}:
        return Event.Side.RIGHT
    if not lowered:
        return ''
    return None


def _measurement(row: ParsedRow, amount: str, unit: str, label: str):
    """A volume. An empty amount is unknown and does not warn, even if the unit is empty."""
    if amount == '':
        return None
    try:
        number = float(amount)
    except ValueError:
        row.warn('bad_measurement', field=label)
        return {'amount': amount, 'unit': unit, 'ml': None}
    if not math.isfinite(number) or number < 0:
        row.warn('bad_measurement', field=label)
        return {'amount': amount, 'unit': unit, 'ml': None}
    normalized = unit.strip().lower()
    if normalized == 'ml':
        ml = number
    elif normalized == 'floz':
        ml = number * ML_PER_FLOZ
    elif normalized == '':
        row.warn('missing_or_unknown_unit', label=label, unit='')
        ml = None
    else:
        row.warn('missing_or_unknown_unit', label=label, unit=unit)
        ml = None
    return {'amount': number, 'unit': unit.strip(), 'ml': ml}


def _known_ml(items) -> float | None:
    values = [
        item['ml'] for item in items if item is not None and item.get('ml') is not None
    ]
    if not values:
        return None
    return float(sum(values))


def _bottle(row: ParsedRow, cleaned: dict) -> None:
    raw_type = cleaned.get('[Bottle Feed] Type', '')
    bottle_type = ''
    if raw_type:
        bottle_type = BOTTLE_TYPES.get(raw_type.strip().lower(), '')
        if not bottle_type:
            row.warn('unknown_enum', field='bottle', value=raw_type)
    volume = _measurement(
        row,
        cleaned.get('[Bottle Feed] Volume', ''),
        cleaned.get('[Bottle Feed] Volume Unit', ''),
        'bottle_volume',
    )
    breast = _measurement(
        row,
        cleaned.get('[Bottle Feed] Breast Milk Volume', ''),
        cleaned.get('[Bottle Feed] Breast Milk Volume Unit', ''),
        'breast_milk_volume',
    )
    formula = _measurement(
        row,
        cleaned.get('[Bottle Feed] Formula Volume', ''),
        cleaned.get('[Bottle Feed] Formula Volume Unit', ''),
        'formula_volume',
    )
    volume_ml = volume.get('ml') if volume and volume.get('ml') is not None else None
    if volume_ml is None:
        volume_ml = _known_ml((breast, formula))
    row.mapped['archive'] = {
        'bottle_type': bottle_type,
        'bottle_type_raw': raw_type,
        'formula_name': cleaned.get('[Bottle Feed] Formula Name', ''),
        'volume': volume,
        'breast_milk': breast,
        'formula': formula,
        'volume_ml': volume_ml,
    }


def _pump(row: ParsedRow, cleaned: dict) -> None:
    if not row.mapped.get('ended_at'):
        epoch = _epoch(cleaned.get('[Pump] End Date/time (Epoch)', ''))
        if epoch not in (None, 'invalid'):
            row.mapped['ended_at'] = epoch.astimezone(timezone.utc).isoformat()
        elif epoch == 'invalid':
            row.warn('invalid_epoch', label='pump_end')
    left = _measurement(
        row,
        cleaned.get('[Pump] Left Volume', ''),
        cleaned.get('[Pump] Left Volume Unit', ''),
        'pump_left',
    )
    right = _measurement(
        row,
        cleaned.get('[Pump] Right Volume', ''),
        cleaned.get('[Pump] Right Volume Unit', ''),
        'pump_right',
    )
    total = _measurement(
        row,
        cleaned.get('[Pump] Total Volume', ''),
        cleaned.get('[Pump] Total Volume Unit', ''),
        'pump_total',
    )
    volume_ml = total.get('ml') if total and total.get('ml') is not None else None
    if volume_ml is None:
        volume_ml = _known_ml((left, right))
    duration_raw = cleaned.get('[Pump] Duration (Seconds)', '')
    duration_seconds = None
    if duration_raw != '':
        try:
            parsed_duration = float(duration_raw)
        except ValueError:
            row.warn('bad_duration', label='pump')
        else:
            if math.isfinite(parsed_duration) and parsed_duration >= 0:
                duration_seconds = int(round(parsed_duration))
            else:
                row.warn('bad_duration', label='pump')
    left_ml = left.get('ml') if left and left.get('ml') is not None else None
    right_ml = right.get('ml') if right and right.get('ml') is not None else None
    row.mapped['archive'] = {
        'left': left,
        'right': right,
        'total': total,
        'left_ml': left_ml,
        'right_ml': right_ml,
        'duration_seconds': duration_seconds,
        'ended_at': row.mapped.get('ended_at'),
        'volume_ml': volume_ml,
        'mode': 'sides' if left_ml is not None or right_ml is not None else 'total',
    }


def _diaper(row: ParsedRow, cleaned: dict) -> None:
    raw = cleaned.get('[Diaper] Type', '') or cleaned.get('[Diaper] Status', '')
    detail = {
        'detail': cleaned.get('[Diaper] Detail', ''),
        'dirty_color': cleaned.get('[Diaper] Dirty Color', ''),
        'dirty_texture': cleaned.get('[Diaper] Dirty Texture', ''),
    }
    if any(detail.values()):
        row.mapped['archive'] = detail
    if raw == '':
        row.warn('missing_diaper_status')
        row.mapped['diaper_type'] = ''
        return
    mapped = DIAPER_STATUS.get(raw.strip().lower())
    if mapped is None:
        row.warn('unknown_enum', field='diaper', value=raw)
        row.mapped['diaper_type'] = ''
        row.mapped['raw_status'] = raw
        return
    row.mapped['diaper_type'] = mapped


def _sleep(row: ParsedRow, cleaned: dict) -> None:
    if not row.mapped.get('ended_at'):
        zone = ZoneInfo(row.mapped.get('timezone') or 'UTC')
        readable = _wall_time(
            row,
            cleaned.get('[Sleep] End Date/time', ''),
            zone,
            'sleep_end',
        )
        epoch = _epoch(cleaned.get('[Sleep] End Date/time (Epoch)', ''))
        if readable or epoch:
            _compare_clocks(row, readable, epoch, 'sleep_end')
            chosen = _choose_instant(readable, epoch)
            if chosen is not None:
                row.mapped['ended_at'] = chosen.astimezone(timezone.utc).isoformat()
    row.mapped['archive'] = {
        'ended_at': row.mapped.get('ended_at'),
        'duration_seconds': cleaned.get('[Sleep] Duration (Seconds)', ''),
    }


def _growth(row: ParsedRow, cleaned: dict) -> None:
    weight = cleaned.get('[Growth] Weight', '')
    weight_unit = cleaned.get('[Growth] Weight Unit', '')
    height = cleaned.get('[Growth] Height', '')
    height_unit = cleaned.get('[Growth] Height Unit', '')
    head = cleaned.get('[Growth] Head Size', '') or cleaned.get('[Growth] Head', '')
    head_unit = cleaned.get('[Growth] Head Size Unit', '') or cleaned.get(
        '[Growth] Head Unit', ''
    )
    _flag_unit_pair(row, weight, weight_unit, 'weight')
    _flag_unit_pair(row, height, height_unit, 'height')
    _flag_unit_pair(row, head, head_unit, 'head')
    row.mapped['archive'] = {
        'weight': weight,
        'weight_unit': weight_unit,
        'height': height,
        'height_unit': height_unit,
        'head': head,
        'head_unit': head_unit,
    }


def _baby_first(row: ParsedRow, cleaned: dict) -> None:
    milestone = cleaned.get('[Baby First] Baby First', '')
    row.mapped['archive'] = {'milestone': milestone}


def _solids(row: ParsedRow, cleaned: dict) -> None:
    row.mapped['archive'] = {
        'foods': cleaned.get('[Solids] Foods', ''),
        'amount': cleaned.get('[Solids] Amount', ''),
        'reaction': cleaned.get('[Solids] Reaction', ''),
    }


NATIVE_KEY_PREFIX = 'bt-'


def native_event_id(activity_id: str):
    """`bt-<uuid>` is the export key for an event logged in this app."""
    if not activity_id or not activity_id.startswith(NATIVE_KEY_PREFIX):
        return None
    try:
        return uuid.UUID(activity_id[len(NATIVE_KEY_PREFIX) :])
    except ValueError:
        return None


def _event_for_activity(household, activity_id: str):
    existing = Event.all_objects.filter(
        household=household,
        source_system=SOURCE,
        source_activity_id=activity_id,
    ).first()
    if existing is not None:
        return existing
    native_id = native_event_id(activity_id)
    if native_id is None:
        return None
    return Event.all_objects.filter(household=household, pk=native_id).first()


def _medical(row: ParsedRow, cleaned: dict) -> None:
    value = cleaned.get('[Temperature] Value', '')
    unit = cleaned.get('[Temperature] Unit', '')
    if value != '' and unit != '':
        _temperature(row, value, unit)
    name = cleaned.get('[Medical] Medication', '') or cleaned.get('[Medical] Name', '')
    row.mapped['archive'] = {
        'name': name,
        'dose': cleaned.get('[Medical] Dose', ''),
        'dose_unit': cleaned.get('[Medical] Dose Unit', ''),
        'temperature': cleaned.get('[Temperature] Value', ''),
        'temperature_unit': cleaned.get('[Temperature] Unit', ''),
    }


def _temperature(row: ParsedRow, value: str, unit: str) -> None:
    try:
        number = float(value)
    except ValueError:
        row.warn('bad_measurement', field='temperature')
        return
    if not math.isfinite(number):
        row.warn('bad_measurement', field='temperature')
        return
    normalized = unit.strip().lower()
    implausible = False
    if normalized in {'c', 'celsius'} and (number < 30 or number > 45):
        implausible = True
    if normalized in {'f', 'fahrenheit'} and (number < 90 or number > 110):
        implausible = True
    if implausible:
        row.warn('implausible_unit', field='temperature', unit=unit)
    if normalized not in {'c', 'celsius', 'f', 'fahrenheit'}:
        row.warn('unknown_unit', field='temperature', unit=unit)


def _flag_unit_pair(row, value: str, unit: str, field_name: str) -> None:
    if value == '':
        return
    if unit == '':
        row.warn('missing_or_unknown_unit', label=field_name, unit='')


def fingerprint(mapped: dict) -> str:
    payload = {
        'kind': mapped.get('kind'),
        'original_type': mapped.get('original_type') or '',
        'occurred_at': mapped.get('occurred_at'),
        'ended_at': mapped.get('ended_at'),
        'left_seconds': mapped.get('left_seconds'),
        'right_seconds': mapped.get('right_seconds'),
        'start_side': mapped.get('start_side'),
        'end_side': mapped.get('end_side'),
        'diaper_type': mapped.get('diaper_type'),
        'raw_status': mapped.get('raw_status') or '',
        'note': mapped.get('note') or '',
        'archive': mapped.get('archive') or {},
        'photo_names': mapped.get('photo_names') or [],
        'caregiver_name': mapped.get('caregiver_name') or '',
        'editor_name': mapped.get('editor_name') or '',
        'manual_entry': bool(mapped.get('manual_entry')),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _read_upload(uploaded) -> bytes:
    limit = settings.IMPORT_MAX_BYTES
    size = getattr(uploaded, 'size', None)
    if size is not None and size > limit:
        raise ValidationError('This CSV is too large to import.')
    if hasattr(uploaded, 'seek'):
        uploaded.seek(0)
    parts = []
    total = 0
    for chunk in uploaded.chunks():
        total += len(chunk)
        if total > limit:
            raise ValidationError('This CSV is too large to import.')
        parts.append(chunk)
    return b''.join(parts)


def stored_bytes(batch) -> bytes | None:
    """CSV bytes from PostgreSQL, or None after retention purge."""
    from tracker.extra_models import ImportFile

    if not batch.stored_name:
        return None
    row = ImportFile.objects.filter(batch=batch).only('content').first()
    if row is None:
        return None
    content = row.content
    if isinstance(content, memoryview):
        return content.tobytes()
    return bytes(content)


@transaction.atomic
def stage_upload(
    *, actor, household, baby, uploaded, text: str | None = None, now=None
):
    from tracker.extra_models import ImportFile

    now = now or dj_timezone.now()
    content = _read_upload(uploaded)
    if len(content) > settings.IMPORT_MAX_BYTES:
        raise ValidationError('This CSV is too large to import.')
    if text is not None and len(text.encode('utf-8')) > settings.IMPORT_MAX_BYTES:
        raise ValidationError('This CSV is too large to import.')
    try:
        decoded = content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValidationError('Upload a UTF-8 CSV file.') from exc
    batch = ImportBatch(
        household=household,
        baby=baby,
        status=ImportBatch.Status.STAGED,
        original_name=(uploaded.name or '')[:255],
        stored_name='postgres',
        purge_after=now + timedelta(days=settings.IMPORT_RETENTION_DAYS),
    )
    batch.save(actor=actor)
    ImportFile.objects.create(batch=batch, content=content)
    _fill_rows(batch, decoded)
    return batch


@transaction.atomic
def stage_text(*, actor, household, baby, text: str, now=None, filename: str = ''):
    """Stage CSV text that is already in memory (tests)."""
    now = now or dj_timezone.now()
    if len(text.encode()) > settings.IMPORT_MAX_BYTES:
        raise ValidationError('This CSV is too large to import.')
    batch = ImportBatch(
        household=household,
        baby=baby,
        status=ImportBatch.Status.STAGED,
        original_name=filename[:255],
        stored_name='memory',
        purge_after=now + timedelta(days=settings.IMPORT_RETENTION_DAYS),
    )
    batch.save(actor=actor)
    _fill_rows(batch, text)
    return batch


def _fill_rows(batch, text: str) -> None:
    parsed = parse_csv(io.StringIO(text))
    seen: dict[str, int] = {}
    profile = None
    counts: dict[str, int] = {}
    activity_ids = [row.activity_id for row in parsed if row.activity_id]
    existing = {}
    if activity_ids:
        existing = {
            event.source_activity_id: event
            for event in Event.all_objects.filter(
                household_id=batch.household_id,
                source_system=SOURCE,
                source_activity_id__in=activity_ids,
            )
        }
        native_ids = [
            native_id
            for activity_id in activity_ids
            if activity_id not in existing
            for native_id in [native_event_id(activity_id)]
            if native_id is not None
        ]
        if native_ids:
            native_events = {
                event.pk: event
                for event in Event.all_objects.filter(
                    household_id=batch.household_id,
                    pk__in=native_ids,
                )
            }
            for activity_id in activity_ids:
                native_id = native_event_id(activity_id)
                event = native_events.get(native_id)
                if event is not None:
                    existing[activity_id] = event
    staged_rows = []
    for row in parsed:
        is_profile = row.mapped.get('kind') == 'profile'
        found = existing.get(row.activity_id) if row.activity_id else None
        if (
            found is not None
            and found.baby_id != batch.baby_id
            and not is_profile
            and row.classification != ImportRow.Classification.ERROR
        ):
            row.fail('different_baby')
        if (
            row.activity_id
            and not is_profile
            and row.classification != ImportRow.Classification.ERROR
        ):
            if row.activity_id in seen:
                row.warn('duplicate_in_file')
                row.mapped['duplicate_of_row'] = seen[row.activity_id]
            else:
                seen[row.activity_id] = row.row_number
        if is_profile:
            profile = {
                'profile_name': row.mapped.get('profile_name', ''),
                'birth_date': row.mapped.get('birth_date', ''),
                'birth_date_adjusted': row.mapped.get('birth_date_adjusted', ''),
                'sex': row.mapped.get('sex', ''),
                'profile_type': row.mapped.get('profile_type', ''),
            }
        disposition = _disposition(batch, row, existing=existing)
        staged_rows.append(
            ImportRow(
                batch=batch,
                row_number=row.row_number,
                record_type=row.record_type,
                source_activity_id=row.activity_id,
                classification=row.classification,
                disposition=disposition,
                decision='pending',
                warnings=row.warnings,
                mapped=row.mapped,
                raw=row.raw,
                fingerprint=row.mapped.get('fingerprint', ''),
            )
        )
        counts[row.record_type or 'blank'] = (
            counts.get(row.record_type or 'blank', 0) + 1
        )
    if staged_rows:
        ImportRow.objects.bulk_create(staged_rows, batch_size=BULK_BATCH)
    truncated_row = next(
        (row.row_number for row in parsed if row.mapped.get('truncated')),
        None,
    )
    summary = {'counts': counts, 'rows': len(parsed)}
    if truncated_row is not None:
        summary['truncated'] = True
        summary['truncated_at_row'] = truncated_row
    batch.profile = profile
    batch.summary = summary
    batch.save(actor=batch.created_by, expected_version=batch.version)
    logger.info(
        'import staged batch=%s rows=%s',
        batch.pk,
        len(parsed),
    )


def _disposition(batch, row: ParsedRow, *, existing=None) -> str:
    if row.mapped.get('kind') == 'profile':
        return 'profile'
    if row.classification == ImportRow.Classification.ERROR:
        return 'blocked'
    if any(item.get('code') == 'duplicate_in_file' for item in row.warnings):
        return 'duplicate'
    if not row.activity_id:
        return 'new'
    if existing is None:
        found = _event_for_activity(batch.household, row.activity_id)
    else:
        found = existing.get(row.activity_id)
    if found is None:
        return 'new'
    existing = found
    if existing.baby_id != batch.baby_id:
        return 'blocked'
    if existing.deleted_at is not None:
        return 'reimport'
    if existing.import_fingerprint and existing.import_fingerprint == row.mapped.get(
        'fingerprint'
    ):
        return 'already'
    return 'changed'


def _validate_name_map(household_id, name_map: dict) -> dict[str, str]:
    member_ids = {
        str(user_id)
        for user_id in Membership.objects.filter(
            household_id=household_id,
            is_active=True,
        ).values_list('user_id', flat=True)
    }
    cleaned = {}
    for name, user_id in name_map.items():
        mapped_id = str(user_id) if user_id else ''
        if mapped_id and mapped_id not in member_ids:
            raise ValidationError(
                {'name_map': 'Mapped caregiver must belong to this household.'}
            )
        cleaned[str(name)] = mapped_id
    return cleaned


def _refresh_name_map_dispositions(batch, name_map: dict[str, str]) -> None:
    candidates = list(
        batch.rows.filter(
            disposition__in={'already', 'changed'},
            source_activity_id__gt='',
        ).exclude(classification=ImportRow.Classification.ERROR)
    )
    if not candidates:
        return
    activity_ids = [row.source_activity_id for row in candidates]
    existing = {
        event.source_activity_id: event
        for event in Event.all_objects.filter(
            household_id=batch.household_id,
            source_system=SOURCE,
            source_activity_id__in=activity_ids,
        )
    }
    native_ids = [
        native_id
        for activity_id in activity_ids
        if activity_id not in existing
        for native_id in [native_event_id(activity_id)]
        if native_id is not None
    ]
    if native_ids:
        native_events = {
            event.pk: event
            for event in Event.all_objects.filter(
                household_id=batch.household_id,
                pk__in=native_ids,
            )
        }
        for activity_id in activity_ids:
            native_id = native_event_id(activity_id)
            event = native_events.get(native_id)
            if event is not None:
                existing[activity_id] = event
    updated = []
    for row in candidates:
        current = existing.get(row.source_activity_id)
        if current is None or current.baby_id != batch.baby_id:
            continue
        live = _live_disposition(row, current, name_map=name_map)
        if live != row.disposition:
            row.disposition = live
            updated.append(row)
    if updated:
        ImportRow.objects.bulk_update(updated, ['disposition'], batch_size=BULK_BATCH)


def set_name_map(batch, name_map: dict, *, actor=None) -> None:
    """Map an export name to a user id, or leave it unmapped.

    Unmapped names stay attribution text. This never creates a user.
    """
    if batch.status != ImportBatch.Status.STAGED:
        raise ValidationError(
            'Caregiver names can only be mapped while the batch is staged.'
        )
    actor = actor or batch.updated_by
    cleaned = _validate_name_map(batch.household_id, name_map)
    batch.name_map = cleaned
    batch.save(actor=actor, expected_version=batch.version)
    _refresh_name_map_dispositions(batch, cleaned)


def set_decisions(batch, decisions: dict[str, str]) -> None:
    """Store keep/apply/pending for submitted rows only.

    One UPDATE per decision value. A row id wins over an activity id for the
    same row. Rows that were not in `decisions` are left alone.
    """
    parsed_keys: list[tuple[str, uuid.UUID | None, str]] = []
    candidate_pks: list[uuid.UUID] = []
    for key, choice in decisions.items():
        text = str(key)
        try:
            parsed = uuid.UUID(text)
        except ValueError:
            parsed = None
        else:
            candidate_pks.append(parsed)
        parsed_keys.append((text, parsed, choice))
    existing_pks = (
        set(batch.rows.filter(pk__in=candidate_pks).values_list('pk', flat=True))
        if candidate_pks
        else set()
    )
    by_pk = {choice: [] for choice in DECISIONS}
    by_activity = {choice: [] for choice in DECISIONS}
    blocked_pks = []
    for text, parsed, choice in parsed_keys:
        if parsed is not None and parsed in existing_pks:
            if choice in DECISIONS:
                by_pk[choice].append(parsed)
            else:
                blocked_pks.append(parsed)
        elif choice in DECISIONS:
            by_activity[choice].append(text)
    for choice, activity_ids in by_activity.items():
        if not activity_ids:
            continue
        queryset = batch.rows.filter(source_activity_id__in=activity_ids)
        claimed = [pk for ids in by_pk.values() for pk in ids]
        claimed.extend(blocked_pks)
        if claimed:
            queryset = queryset.exclude(pk__in=claimed)
        queryset.update(decision=choice)
    for choice, row_ids in by_pk.items():
        if row_ids:
            batch.rows.filter(pk__in=row_ids).update(decision=choice)


def abandon(batch, *, actor) -> None:
    if batch.status != ImportBatch.Status.STAGED:
        raise ValidationError('Only a staged batch can be abandoned.')
    batch.status = ImportBatch.Status.ABANDONED
    batch.save(actor=actor, expected_version=batch.version)


@transaction.atomic
def commit_batch(batch, *, actor, skip_errors: bool = False):
    locked = ImportBatch.all_objects.select_for_update().get(pk=batch.pk)
    if locked.status != ImportBatch.Status.STAGED:
        raise ValidationError('This batch is not staged.')
    if locked.purged_at is not None:
        raise ValidationError('This batch was purged and cannot be committed.')
    if (locked.summary or {}).get('truncated') or locked.rows.filter(
        mapped__truncated=True
    ).exists():
        raise ValidationError(
            'This CSV stopped parsing after a syntax error; fix the file before importing.'
        )
    errors = locked.rows.filter(classification=ImportRow.Classification.ERROR)
    if errors.exists() and not skip_errors:
        raise ValidationError('Fix or skip rows with errors before committing.')
    skipped: list[dict] = []
    created = _commit_rows(locked, actor, skip_errors=skip_errors, skipped=skipped)
    locked.status = ImportBatch.Status.COMMITTED
    summary = dict(locked.summary or {})
    summary['committed'] = created
    if skipped:
        summary['skipped'] = skipped
    locked.summary = summary
    locked.save(actor=actor, expected_version=locked.version)
    logger.info('import committed batch=%s records=%s', locked.pk, created)
    return locked


def _commit_rows(
    batch, actor, *, skip_errors: bool = False, skipped: list[dict] | None = None
) -> int:
    """Insert and update events in batches, with one audit row per write.

    Field checks still run through full_clean. Uniqueness, including one open
    sleep per baby, is enforced by the database inside this transaction.
    """
    _validate_name_map(batch.household_id, batch.name_map or {})
    rows = list(batch.rows.select_for_update().order_by('row_number'))
    activity_ids = [
        row.source_activity_id
        for row in rows
        if row.source_activity_id
        and row.classification != ImportRow.Classification.ERROR
        and row.disposition not in {'profile', 'duplicate', 'blocked'}
    ]
    existing = {}
    if activity_ids:
        existing = {
            event.source_activity_id: event
            for event in Event.all_objects.select_for_update().filter(
                household_id=batch.household_id,
                source_system=SOURCE,
                source_activity_id__in=activity_ids,
            )
        }
        native_ids = []
        for activity_id in activity_ids:
            if activity_id in existing:
                continue
            native_id = native_event_id(activity_id)
            if native_id is not None:
                native_ids.append(native_id)
        if native_ids:
            native_events = {
                event.pk: event
                for event in Event.all_objects.select_for_update().filter(
                    household_id=batch.household_id,
                    pk__in=native_ids,
                )
            }
            for activity_id in activity_ids:
                native_id = native_event_id(activity_id)
                event = native_events.get(native_id)
                if event is not None:
                    existing[activity_id] = event
    if batch.baby.household_id != batch.household_id:
        raise ValidationError({'baby': 'Baby belongs to a different household.'})
    now = dj_timezone.now()
    content_type = ContentType.objects.get_for_model(Event)
    new_events = []
    changed_events = []
    audits = []
    links = []
    touched = []
    skipped_rows = []
    todo = []
    for row in rows:
        current = existing.get(row.source_activity_id)
        if current is not None and current.baby_id != batch.baby_id:
            if row.classification != ImportRow.Classification.ERROR:
                exc = ValidationError('This record already belongs to another baby.')
                if not skip_errors:
                    raise exc
                _record_skipped_row(row, exc, skipped, skipped_rows)
            continue
        live = _live_disposition(row, current, name_map=batch.name_map)
        if not _row_is_committed(row, disposition=live):
            continue
        todo.append(row)
    for row in todo:
        planned = _plan_row(
            batch,
            row,
            actor,
            existing.get(row.source_activity_id),
            now,
            content_type,
            skip_errors=skip_errors,
            skipped=skipped,
            skipped_rows=skipped_rows,
        )
        if planned is None:
            continue
        event, audits_for_row, link = planned
        if event._state.adding:
            new_events.append(event)
        else:
            changed_events.append(event)
        audits.extend(audits_for_row)
        links.append(link)
        row.event = event
        touched.append(row)
    try:
        _bulk_insert(Event.all_objects, new_events)
        _bulk_change(changed_events)
        if audits:
            _write_audits(audits)
        if links:
            ImportLink.objects.bulk_create(links, batch_size=BULK_BATCH)
        if touched:
            ImportRow.objects.bulk_update(touched, ['event'], batch_size=BULK_BATCH)
        if skipped_rows:
            ImportRow.objects.bulk_update(
                skipped_rows,
                ['classification', 'disposition', 'warnings'],
                batch_size=BULK_BATCH,
            )
    except IntegrityError as exc:
        raise ValidationError(
            {'__all__': 'This record conflicts with an existing one.'}
        ) from exc
    return len(touched)


def _live_disposition(row, existing, *, name_map=None) -> str:
    if row.mapped.get('kind') == 'profile' or row.disposition == 'profile':
        return 'profile'
    if row.classification == ImportRow.Classification.ERROR:
        return 'blocked'
    if any(item.get('code') == 'duplicate_in_file' for item in (row.warnings or [])):
        return 'duplicate'
    if not row.source_activity_id:
        return 'new'
    if existing is None:
        return 'new'
    if existing.deleted_at is not None:
        return 'reimport'
    fingerprint_value = (row.mapped or {}).get('fingerprint') or row.fingerprint
    if existing.import_fingerprint and existing.import_fingerprint == fingerprint_value:
        caregiver = (row.mapped or {}).get('caregiver_name') or ''
        mapped_user = (name_map or {}).get(caregiver) or ''
        if mapped_user and str(existing.attributed_to_id or '') != str(mapped_user):
            return 'changed'
        return 'already'
    return 'changed'


def _row_is_committed(row, *, disposition=None) -> bool:
    if row.classification == ImportRow.Classification.ERROR:
        return False
    current = row.disposition if disposition is None else disposition
    if current in {'profile', 'duplicate', 'blocked', 'already'}:
        return False
    if current in {'changed', 'reimport'} and row.decision != 'apply':
        return False
    return True


def _record_skipped_row(row, exc, skipped, skipped_rows):
    messages = list(exc.messages)
    detail = '; '.join(messages)
    row.classification = ImportRow.Classification.ERROR
    row.disposition = 'blocked'
    warnings = list(row.warnings or [])
    warnings.append({'code': 'validation_failed', 'message': detail})
    row.warnings = warnings
    if skipped is not None:
        skipped.append({'row': row.row_number, 'errors': messages})
    if skipped_rows is not None:
        skipped_rows.append(row)


def _plan_row(
    batch,
    row,
    actor,
    existing,
    now,
    content_type,
    *,
    skip_errors=False,
    skipped=None,
    skipped_rows=None,
):
    fields = _event_fields(batch, row)
    if fields is None:
        return None
    if existing is None:
        event = Event(
            pk=uuid.uuid4(),
            baby_id=batch.baby_id,
            household_id=batch.household_id,
            recorded_at=now,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
            version=1,
            deleted_at=None,
            **fields,
        )
        try:
            event.full_clean(
                exclude=BULK_CLEAN_EXCLUDE,
                validate_unique=False,
                validate_constraints=False,
            )
        except ValidationError as exc:
            if skip_errors:
                _record_skipped_row(row, exc, skipped, skipped_rows)
                return None
            detail = '; '.join(exc.messages)
            raise ValidationError(
                {'__all__': f'Row {row.row_number} could not be imported: {detail}'}
            ) from exc
        audits = [
            _audit(
                content_type,
                event,
                actor,
                AuditEntry.Action.CREATE,
                diff_snapshots({}, snapshot(event)),
                now,
            )
        ]
        link = ImportLink(
            batch=batch,
            event=event,
            action=ImportLink.Action.CREATED,
            preimage={},
            imported_version=event.version,
        )
        return event, audits, link
    before = snapshot(existing)
    audits = []
    if existing.deleted_at is not None:
        existing.deleted_at = None
        existing.version += 1
        existing.updated_by = actor
        existing.updated_at = now
        audits.append(
            _audit(
                content_type,
                existing,
                actor,
                AuditEntry.Action.RESTORE,
                diff_snapshots(before, snapshot(existing)),
                now,
            )
        )
        before = snapshot(existing)
        action = ImportLink.Action.RESTORED
    else:
        action = ImportLink.Action.UPDATED
    for name, value in fields.items():
        setattr(existing, name, value)
    existing.baby_id = batch.baby_id
    existing.household_id = batch.household_id
    try:
        existing.full_clean(
            exclude=BULK_CLEAN_EXCLUDE,
            validate_unique=False,
            validate_constraints=False,
        )
    except ValidationError as exc:
        if skip_errors:
            _record_skipped_row(row, exc, skipped, skipped_rows)
            return None
        detail = '; '.join(exc.messages)
        raise ValidationError(
            {'__all__': f'Row {row.row_number} could not be imported: {detail}'}
        ) from exc
    existing.version += 1
    existing.updated_by = actor
    existing.updated_at = now
    changes = diff_snapshots(before, snapshot(existing))
    if changes:
        audits.append(
            _audit(
                content_type,
                existing,
                actor,
                AuditEntry.Action.UPDATE,
                changes,
                now,
            )
        )
    link = ImportLink(
        batch=batch,
        event=existing,
        action=action,
        preimage=before,
        imported_version=existing.version,
    )
    return existing, audits, link


def _audit(content_type, event, actor, action, changes, now):
    return AuditEntry(
        content_type=content_type,
        object_id=str(event.pk),
        actor=actor,
        action=action,
        at=now,
        changes=changes,
    )


def _write_audits(audits) -> None:
    """Append import audits through AuditEntry.save().

    The append-only table rejects bulk_create. save() requires actor_id and
    assigns the monotonic seq from tracker_auditentry_seq.
    """
    for entry in audits:
        entry.save()


def _plain_queryset(model):
    """Base queryset so bulk writes are not blocked by the audit guard."""
    return models.QuerySet(model=model)


def _bulk_insert(manager, objs):
    if not objs:
        return
    models.QuerySet.bulk_create(
        _plain_queryset(manager.model), objs, batch_size=BULK_BATCH
    )


def _bulk_change(objs):
    if not objs:
        return
    models.QuerySet.bulk_update(
        _plain_queryset(Event),
        objs,
        EVENT_UPDATE_FIELDS,
        batch_size=BULK_BATCH,
    )


def _event_fields(batch, row):
    mapped = row.mapped or {}
    kind = mapped.get('kind')
    if kind in (None, 'profile'):
        return None
    occurred = _parse_iso(mapped.get('occurred_at'))
    if occurred is None:
        return None
    ended = _parse_iso(mapped.get('ended_at'))
    name = mapped.get('caregiver_name') or ''
    user_id = (batch.name_map or {}).get(name) or ''
    fields = {
        'kind': kind if kind in Event.Kind.values else Event.Kind.UNKNOWN,
        'occurred_at': occurred,
        'notes': (mapped.get('note') or '')[:2000],
        'attributed_name': name[:200],
        'attributed_to_id': user_id or None,
        'photo_names': mapped.get('photo_names') or [],
        'archive': mapped.get('archive'),
        'import_fingerprint': mapped.get('fingerprint') or row.fingerprint,
        'source_system': SOURCE,
        'source_activity_id': row.source_activity_id,
        'import_batch': batch,
        'diaper_type': '',
        'feed_state': '',
        'feed_source': '',
        'feed_ended_at': None,
        'left_seconds': None,
        'right_seconds': None,
        'start_side': '',
        'end_side': '',
        'totals_overridden': False,
        'sleep_active': False,
    }
    if kind == Event.Kind.SLEEP:
        # Historical imports stay inactive so a CSV row cannot become the
        # baby's running sleep timer.
        fields['sleep_active'] = False
    if kind == Event.Kind.DIAPER:
        fields['diaper_type'] = mapped.get('diaper_type') or ''
        if not fields['diaper_type']:
            fields['kind'] = Event.Kind.UNKNOWN
            fields['archive'] = {
                'raw_status': mapped.get('raw_status', ''),
                **(mapped.get('archive') or {}),
            }
    if kind == Event.Kind.FEED:
        fields.update(
            {
                'feed_state': Event.FeedState.FINISHED,
                'feed_source': (
                    Event.FeedSource.MANUAL
                    if mapped.get('manual_entry')
                    else Event.FeedSource.IMPORT
                ),
                'feed_ended_at': ended,
                'left_seconds': mapped.get('left_seconds'),
                'right_seconds': mapped.get('right_seconds'),
                'start_side': mapped.get('start_side') or '',
                'end_side': mapped.get('end_side') or '',
                'totals_overridden': True,
            }
        )
    return fields


def _parse_iso(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return None
    return parsed


MUTABLE_REVERT = (
    'occurred_at',
    'notes',
    'diaper_type',
    'feed_state',
    'feed_source',
    'feed_ended_at',
    'left_seconds',
    'right_seconds',
    'start_side',
    'end_side',
    'totals_overridden',
    'attributed_name',
    'attributed_to_id',
    'import_fingerprint',
    'photo_names',
    'archive',
    'sleep_active',
    'kind',
    'source_system',
    'source_activity_id',
    'import_batch_id',
)


def rollback_preview(batch):
    edited = []
    for link in batch.links.select_related('event'):
        event = Event.all_objects.get(pk=link.event_id)
        if event.version != link.imported_version:
            edited.append(event)
    return edited


@transaction.atomic
def rollback_batch(batch, *, actor, decisions: dict | None = None):
    decisions = decisions or {}
    locked = ImportBatch.all_objects.select_for_update().get(pk=batch.pk)
    if locked.status != ImportBatch.Status.COMMITTED:
        raise ValidationError('Only a committed batch can be rolled back.')
    if locked.purged_at is not None:
        raise ValidationError('A purged batch cannot be rolled back.')
    pending = []
    links = list(locked.links.select_related('event'))
    for link in links:
        event = Event.all_objects.select_for_update().get(pk=link.event_id)
        if event.version != link.imported_version:
            choice = decisions.get(str(event.pk))
            if choice not in {'keep', 'remove'}:
                pending.append(event)
    if pending:
        raise RollbackNeedsDecision(pending)
    for link in links:
        event = Event.all_objects.select_for_update().get(pk=link.event_id)
        choice = decisions.get(str(event.pk))
        if event.version != link.imported_version and choice == 'keep':
            link.rollback_choice = 'keep'
            link.save(update_fields=['rollback_choice'])
            continue
        if event.import_batch_id is not None and event.import_batch_id != locked.pk:
            raise ValidationError(
                'Cannot roll back a record updated by a newer import batch.'
            )
        if (
            link.action
            in {
                ImportLink.Action.UPDATED,
                ImportLink.Action.RESTORED,
            }
            and not link.preimage
        ):
            raise ValidationError('This import can no longer be rolled back.')
        if link.action == ImportLink.Action.UPDATED:
            _revert_update(event, link, actor)
        elif link.action == ImportLink.Action.RESTORED:
            _revert_update(event, link, actor)
            event.refresh_from_db()
            if event.deleted_at is None:
                event.delete(actor=actor, expected_version=event.version)
        elif event.deleted_at is None:
            event.delete(actor=actor, expected_version=event.version)
        link.rollback_choice = choice or 'remove'
        link.save(update_fields=['rollback_choice'])
    locked.status = ImportBatch.Status.ROLLED_BACK
    locked.save(actor=actor, expected_version=locked.version)
    logger.info('import rolled back batch=%s', locked.pk)
    return locked


def _revert_update(event, link, actor):
    if event.deleted_at is not None:
        event.restore(actor=actor, expected_version=event.version)
        event.refresh_from_db()
    preimage = link.preimage or {}
    for name in MUTABLE_REVERT:
        source_name = 'attributed_to' if name == 'attributed_to_id' else name
        if name == 'import_batch_id':
            source_name = 'import_batch'
        if source_name not in preimage:
            continue
        value = preimage[source_name]
        if name in {'occurred_at', 'feed_ended_at'} and isinstance(value, str):
            value = _parse_iso(value)
        setattr(event, name, value)
    event.save(actor=actor, expected_version=event.version)
    if preimage.get('deleted_at') is not None:
        event.refresh_from_db()
        if event.deleted_at is None:
            event.delete(actor=actor, expected_version=event.version)


def backfill_import_fields(*, dry_run: bool = False, batch_id=None, actor=None) -> dict:
    """Fill import fields that were stored empty because a column was unread.

    Only NULL or blank fields are written, and only on events that still
    match the imported version. Counts are the only values returned.
    """
    from tracker.extra_models import ImportBatch, ImportRow

    if not dry_run and actor is None:
        raise ValidationError('An operator actor is required unless dry_run is True.')
    counts = {
        'examined': 0,
        'updated': 0,
        'skipped_edited': 0,
        'unchanged': 0,
        'failed': 0,
    }
    rows = ImportRow.objects.filter(
        batch__status=ImportBatch.Status.COMMITTED,
        event__isnull=False,
    )
    if batch_id:
        rows = rows.filter(batch_id=batch_id)
    for row in rows.order_by('row_number'):
        counts['examined'] += 1
        event = Event.all_objects.filter(pk=row.event_id).first()
        if event is None or event.deleted_at is not None:
            counts['unchanged'] += 1
            continue
        if event.import_batch_id is not None and event.import_batch_id != row.batch_id:
            counts['unchanged'] += 1
            continue
        link = (
            event.import_links.filter(batch_id=row.batch_id)
            .order_by('-imported_version')
            .first()
        )
        imported_version = link.imported_version if link is not None else 1
        if event.version != imported_version:
            counts['skipped_edited'] += 1
            continue
        parsed = _parse_raw(row.row_number, row.raw or {})
        if not _fill_missing(event, parsed.mapped):
            counts['unchanged'] += 1
            continue
        if dry_run:
            counts['updated'] += 1
            continue
        try:
            with transaction.atomic():
                event.save(
                    actor=actor,
                    expected_version=event.version,
                )
                if link is not None:
                    link.imported_version = event.version
                    link.save(update_fields=['imported_version'])
        except VersionConflict:
            counts['skipped_edited'] += 1
            logger.warning(
                'import backfill conflict batch=%s event=%s',
                row.batch_id,
                event.pk,
            )
            continue
        except _BACKFILL_ERRORS as exc:
            counts['failed'] += 1
            logger.warning(
                'import backfill failed batch=%s event=%s error=%s',
                row.batch_id,
                event.pk,
                type(exc).__name__,
            )
            continue
        counts['updated'] += 1
    return counts


def _fill_missing(event, mapped: dict) -> bool:
    kind = mapped.get('kind')
    if kind == Event.Kind.FEED:
        if not event.source_system or event.feed_source not in (
            Event.FeedSource.IMPORT,
            Event.FeedSource.MANUAL,
        ):
            return False
        changed = False
        changed |= _set_if_null(event, 'left_seconds', mapped.get('left_seconds'))
        changed |= _set_if_null(event, 'right_seconds', mapped.get('right_seconds'))
        changed |= _set_if_blank(event, 'start_side', mapped.get('start_side') or '')
        changed |= _set_if_blank(event, 'end_side', mapped.get('end_side') or '')
        if event.feed_ended_at is None:
            ended = _parse_iso(mapped.get('ended_at'))
            if ended is not None:
                event.feed_ended_at = ended
                changed = True
        return changed
    if kind in (Event.Kind.BOTTLE, Event.Kind.PUMP):
        return _fill_archive(event, mapped.get('archive') or {}, volume=True)
    if kind == Event.Kind.SLEEP:
        return _fill_archive(
            event,
            mapped.get('archive') or {},
            keys=('duration_seconds', 'ended_at'),
        )
    if kind == Event.Kind.DIAPER:
        changed = _fill_archive(
            event,
            mapped.get('archive') or {},
            keys=('detail', 'dirty_color', 'dirty_texture'),
        )
        if not event.diaper_type and mapped.get('diaper_type'):
            event.diaper_type = mapped['diaper_type']
            if event.kind == Event.Kind.UNKNOWN:
                event.kind = Event.Kind.DIAPER
            changed = True
        return changed
    return False


def _set_if_null(event, field: str, value) -> bool:
    if value is None or getattr(event, field) is not None:
        return False
    setattr(event, field, value)
    return True


def _set_if_blank(event, field: str, value: str) -> bool:
    if not value or getattr(event, field):
        return False
    setattr(event, field, value)
    return True


def _fill_archive(event, fresh: dict, *, keys=(), volume: bool = False) -> bool:
    if not fresh:
        return False
    current = dict(event.archive or {})
    changed = False
    if (
        volume
        and current.get('volume_ml') in (None, '')
        and fresh.get('volume_ml')
        not in (
            None,
            '',
        )
    ):
        current['volume_ml'] = fresh['volume_ml']
        changed = True
    names = keys or (
        'volume',
        'total',
        'left',
        'right',
        'left_ml',
        'right_ml',
        'breast_milk',
        'formula',
        'bottle_type',
        'bottle_type_raw',
        'formula_name',
        'mode',
        'duration_seconds',
        'ended_at',
    )
    for name in names:
        if current.get(name) not in (None, '') or fresh.get(name) in (None, ''):
            continue
        current[name] = fresh[name]
        changed = True
    if changed:
        event.archive = current
    return changed


def purge_expired(*, now=None) -> int:
    from tracker.extra_models import ImportFile

    now = now or dj_timezone.now()
    removed = 0
    failed: list[str] = []
    batches = ImportBatch.all_objects.filter(
        purge_after__lt=now,
        purged_at__isnull=True,
    )
    for batch in batches:
        actor = batch.updated_by or batch.created_by
        if actor is None:
            logger.warning('import purge skipped batch=%s', batch.pk)
            failed.append(str(batch.pk))
            continue
        try:
            with transaction.atomic():
                locked = ImportBatch.all_objects.select_for_update().get(pk=batch.pk)
                if locked.purged_at is not None:
                    continue
                ImportFile.objects.filter(batch=locked).delete()
                locked.rows.update(raw={}, mapped={}, warnings=[])
                locked.links.update(preimage={})
                if locked.status == ImportBatch.Status.STAGED:
                    locked.status = ImportBatch.Status.ABANDONED
                locked.stored_name = ''
                locked.purged_at = now
                locked.save(actor=actor, expected_version=locked.version)
                removed += 1
        except Exception as exc:
            logger.error(
                'import purge failed batch=%s error=%s',
                batch.pk,
                type(exc).__name__,
            )
            failed.append(str(batch.pk))
    if failed:
        raise RuntimeError(
            f'import purge failed for {len(failed)} batch(es): {", ".join(failed)}'
        )
    return removed
