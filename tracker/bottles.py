"""Manual bottle feeds. Volumes stay on the row, not in logs or telemetry."""

from __future__ import annotations

import logging
import math

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.extra_models import RequestKey
from tracker.models import Event

logger = logging.getLogger(__name__)

BOTTLE_TYPES = {
    'breast_milk': 'Breast milk',
    'formula': 'Formula',
    'mixed': 'Breast milk + formula',
}
UNITS = {'ml': 'ml', 'floz': 'floz'}
ML_PER_FLOZ = 29.5735295625


def create_bottle(
    *,
    actor,
    baby,
    bottle_type: str,
    volume: str,
    unit: str,
    occurred_at,
    idempotency_key: str,
    notes: str = '',
    now=None,
):
    key = require_key(idempotency_key)
    bottle_type = _bottle_type(bottle_type)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    measurement = _volume(volume, unit)
    existing = (
        RequestKey.objects.filter(actor=actor, scope='bottle', key=key)
        .select_related('event')
        .first()
    )
    if existing is not None:
        return _replay_event(existing, baby), True
    now = now or timezone.now()
    notes = _notes(notes)
    archive = _bottle_archive(bottle_type, measurement)
    try:
        with transaction.atomic():
            event = Event(
                baby=baby,
                kind=Event.Kind.BOTTLE,
                occurred_at=occurred_at,
                recorded_at=now,
                notes=notes,
                archive=archive,
            )
            event.save(actor=actor)
            RequestKey.objects.create(
                actor=actor,
                scope='bottle',
                key=key,
                action='create',
                event=event,
            )
    except IntegrityError:
        existing = (
            RequestKey.objects.filter(actor=actor, scope='bottle', key=key)
            .select_related('event')
            .first()
        )
        if existing is None:
            raise
        return _replay_event(existing, baby), True
    return event, False


def update_bottle(
    *,
    actor,
    event,
    expected_version: int,
    bottle_type: str,
    volume: str,
    unit: str,
    occurred_at,
    notes: str,
    now=None,
):
    if event.kind != Event.Kind.BOTTLE:
        raise ValidationError('That entry is not a bottle.')
    bottle_type = _bottle_type(bottle_type)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    measurement = _volume(volume, unit)
    notes = _notes(notes)
    archive = dict(event.archive) if isinstance(event.archive, dict) else {}
    new_ml = None if measurement is None else measurement.get('ml')
    old_ml = archive.get('volume_ml')
    type_changed = archive.get('bottle_type') != bottle_type
    if new_ml is None and old_ml in (None, ''):
        volume_changed = False
    elif new_ml is None or old_ml in (None, ''):
        volume_changed = True
    else:
        old_num = _as_float(old_ml)
        new_num = _as_float(new_ml)
        if old_num is None or new_num is None:
            volume_changed = True
        else:
            volume_changed = not math.isclose(
                old_num, new_num, rel_tol=1e-4, abs_tol=0.01
            )
    if type_changed or volume_changed:
        for stale_key in ('breast_milk', 'formula', 'bottle_type_raw'):
            archive.pop(stale_key, None)
    archive.update(
        {
            'bottle_type': bottle_type,
            'volume': measurement,
            'volume_ml': new_ml,
        }
    )
    event.occurred_at = occurred_at
    event.notes = notes
    event.archive = archive
    event.save(actor=actor, expected_version=expected_version)
    return event


def _as_float(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def last_bottle_ml(baby, *, exclude=None):
    rows = Event.objects.filter(baby=baby, kind=Event.Kind.BOTTLE).order_by(
        '-occurred_at'
    )
    if exclude is not None:
        rows = rows.exclude(pk=exclude)
    for event in rows[:8]:
        archive = event.archive if isinstance(event.archive, dict) else {}
        raw = archive.get('volume_ml')
        if raw in (None, ''):
            continue
        amount = _as_float(raw)
        if amount is not None and math.isfinite(amount):
            return amount
    return None


def log_save_failure() -> None:
    logger.warning('bottle save failed')


def _bottle_type(bottle_type: str) -> str:
    if bottle_type not in BOTTLE_TYPES:
        raise ValidationError({'bottle_type': 'Choose breast milk, formula, or mixed.'})
    return bottle_type


MAX_VOLUME_ML = 2000


def _volume(volume: str, unit: str):
    text = (volume or '').strip()
    if text == '':
        return None
    try:
        number = float(text)
    except ValueError as exc:
        raise ValidationError({'volume': 'Enter a volume or leave it blank.'}) from exc
    if not math.isfinite(number):
        raise ValidationError({'volume': 'Enter a finite volume or leave it blank.'})
    if number < 0:
        raise ValidationError({'volume': 'Volume cannot be negative.'})
    normalized = UNITS.get((unit or '').strip().lower())
    if normalized is None:
        raise ValidationError({'unit': 'Choose ml or fl oz.'})
    ml = number if normalized == 'ml' else number * ML_PER_FLOZ
    if not math.isfinite(ml) or ml > MAX_VOLUME_ML:
        raise ValidationError({'volume': 'Volume cannot exceed 2000 mL.'})
    return {'amount': number, 'unit': normalized, 'ml': ml}


def _bottle_archive(bottle_type, measurement):
    return {
        'bottle_type': bottle_type,
        'bottle_type_raw': '',
        'formula_name': '',
        'volume': measurement,
        'breast_milk': None,
        'formula': None,
        'volume_ml': None if measurement is None else measurement.get('ml'),
    }


def _notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes


def _replay_event(existing: RequestKey, baby):
    if existing.event_id is None or existing.event is None:
        raise ValidationError(
            {
                'idempotency_key': (
                    'This request key was already used for a deleted entry.'
                )
            }
        )
    if (
        existing.event.household_id != baby.household_id
        or existing.event.baby_id != baby.pk
    ):
        raise ValidationError(
            {'idempotency_key': 'This request key belongs to a different baby.'}
        )
    return existing.event
