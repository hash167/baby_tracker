"""Short pump and sleep logs. Amounts and notes stay off telemetry."""

from __future__ import annotations

import logging
import math
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.extra_models import RequestKey
from tracker.models import Event

logger = logging.getLogger(__name__)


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


def create_pump(
    *,
    actor,
    baby,
    volume: str,
    occurred_at,
    idempotency_key: str,
    now=None,
):
    key = require_key(idempotency_key)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    amount = _ml(volume)
    archive = {
        'volume_ml': amount,
        'total': None
        if amount is None
        else {'amount': amount, 'unit': 'ml', 'ml': amount},
    }
    return _once(
        actor,
        baby,
        key,
        'pump',
        Event.Kind.PUMP,
        occurred_at,
        archive,
        now,
    )


def create_sleep(
    *,
    actor,
    baby,
    occurred_at,
    ended_at,
    idempotency_key: str,
    notes: str = '',
    now=None,
):
    key = require_key(idempotency_key)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    now = now or timezone.now()
    reject_if_too_far_future(occurred_at, now=now)
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    if ended_at is not None:
        ended_at = ensure_aware(ended_at, 'ended_at')
        reject_if_too_far_future(ended_at, now=now, field='ended_at')
        if ended_at < occurred_at:
            raise ValidationError({'ended_at': 'End is before the start.'})
    archive = (
        {'duration_seconds': '', 'ended_at': ''}
        if ended_at is None
        else {
            'duration_seconds': max(int((ended_at - occurred_at).total_seconds()), 0),
            'ended_at': ended_at.isoformat(),
        }
    )
    return _once(
        actor,
        baby,
        key,
        'sleep',
        Event.Kind.SLEEP,
        occurred_at,
        archive,
        now,
        notes=notes,
        sleep_active=ended_at is None,
        action='save',
    )


def _ml(volume: str):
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
    return number


def _once(
    actor,
    baby,
    key,
    scope,
    kind,
    occurred_at,
    archive,
    now,
    *,
    notes: str = '',
    sleep_active: bool = False,
    action: str = 'create',
):
    existing = (
        RequestKey.objects.filter(actor=actor, scope=scope, key=key)
        .select_related('event')
        .first()
    )
    if existing is not None:
        return _replay_event(existing, baby), True
    now = now or timezone.now()
    try:
        with transaction.atomic():
            event = Event(
                baby=baby,
                kind=kind,
                occurred_at=occurred_at,
                recorded_at=now,
                notes=notes,
                sleep_active=sleep_active,
                archive=archive,
            )
            event.save(actor=actor)
            RequestKey.objects.create(
                actor=actor,
                scope=scope,
                key=key,
                action=action,
                event=event,
            )
    except IntegrityError:
        existing = (
            RequestKey.objects.filter(actor=actor, scope=scope, key=key)
            .select_related('event')
            .first()
        )
        if existing is None:
            raise
        return _replay_event(existing, baby), True
    return event, False


def log_save_failure(kind: str) -> None:
    logger.warning('%s save failed', kind)


def end_after(start, minutes: str):
    text = (minutes or '').strip()
    if text == '':
        return None
    try:
        count = float(text)
    except ValueError as exc:
        raise ValidationError(
            {'minutes': 'Enter minutes or leave the end blank.'}
        ) from exc
    if not math.isfinite(count):
        raise ValidationError({'minutes': 'Enter minutes or leave the end blank.'})
    if count < 0:
        raise ValidationError({'minutes': 'Minutes cannot be negative.'})
    try:
        return start + timedelta(minutes=count)
    except OverflowError as exc:
        raise ValidationError(
            {'minutes': 'Enter a realistic number of minutes.'}
        ) from exc
