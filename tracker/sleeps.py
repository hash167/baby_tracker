"""Active and manual sleep.

One active sleep per baby. The partial unique index and the baby row lock
both enforce that. Notes stay on the event and out of logs.
"""

from __future__ import annotations

import logging
import traceback
from datetime import datetime

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.extra_models import RequestKey
from tracker.models import BabyProfile, Event

logger = logging.getLogger(__name__)


def open_sleep(baby):
    return (
        Event.objects.filter(baby=baby, kind=Event.Kind.SLEEP, sleep_active=True)
        .order_by('occurred_at')
        .first()
    )


def sleep_end(event):
    raw = (event.archive or {}).get('ended_at') or ''
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _is_open_sleep_conflict(exc: BaseException) -> bool:
    cause = getattr(exc, '__cause__', None)
    name = getattr(getattr(cause, 'diag', None), 'constraint_name', '') or ''
    if name == 'one_open_sleep_per_baby':
        return True
    return 'one_open_sleep_per_baby' in str(exc)


def start_sleep(
    *, actor, baby, occurred_at, idempotency_key: str, notes: str = '', now=None
):
    key = require_key(idempotency_key)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    now = now or timezone.now()
    reject_if_too_far_future(occurred_at, now=now)
    cleaned_notes = _notes(notes)
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, key, baby)
            if prior is not None:
                return prior, True
            existing = open_sleep(baby)
            if existing is not None:
                _remember(actor, key, 'start', existing)
                return existing, False
            event = Event(
                baby=baby,
                kind=Event.Kind.SLEEP,
                occurred_at=occurred_at,
                recorded_at=now,
                notes=cleaned_notes,
                sleep_active=True,
                archive=_archive(occurred_at, None),
            )
            try:
                event.save(actor=actor)
            except ValidationError as exc:
                if not _is_open_sleep_conflict(exc):
                    raise
                existing = open_sleep(baby)
                if existing is None:
                    raise
                _remember(actor, key, 'start', existing)
                return existing, False
            _remember(actor, key, 'start', event)
            return event, False
    except IntegrityError as exc:
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        if _is_open_sleep_conflict(exc):
            existing = open_sleep(baby)
            if existing is not None:
                return existing, False
        raise


def stop_sleep(
    *,
    actor,
    baby,
    idempotency_key: str,
    expected_version,
    event_id=None,
    occurred_at=None,
    ended_at=None,
    notes: str | None = None,
    now=None,
):
    key = require_key(idempotency_key)
    now = now or timezone.now()
    if occurred_at is not None:
        occurred_at = ensure_aware(occurred_at, 'occurred_at')
        reject_if_too_far_future(occurred_at, now=now)
    if ended_at is not None:
        ended_at = ensure_aware(ended_at, 'ended_at')
        reject_if_too_far_future(ended_at, now=now, field='ended_at')
    cleaned_notes = _notes(notes) if notes is not None else None
    with transaction.atomic():
        _lock_baby(baby)
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        event = open_sleep(baby)
        if event is None:
            raise ValidationError('There is no active sleep.')
        if event_id and str(event.pk) != str(event_id):
            raise ValidationError('That sleep is no longer running.')
        _check_version(event, expected_version)
        start = occurred_at if occurred_at is not None else event.occurred_at
        end = ended_at if ended_at is not None else now
        if end < start:
            raise ValidationError({'ended_at': 'End is before the start.'})
        final_notes = cleaned_notes if cleaned_notes is not None else event.notes
        _apply(event, start, end, final_notes)
        event.save(actor=actor, expected_version=event.version)
        _remember(actor, key, 'stop', event)
        event.refresh_from_db()
        return event, False


def save_sleep(
    *,
    actor,
    baby,
    occurred_at,
    ended_at,
    notes: str,
    idempotency_key: str,
    expected_version=None,
    event_id=None,
    now=None,
):
    """Create a nap, or update the one already started or stopped."""
    key = require_key(idempotency_key)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    now = now or timezone.now()
    reject_if_too_far_future(occurred_at, now=now)
    notes = _notes(notes)
    if ended_at is not None:
        ended_at = ensure_aware(ended_at, 'ended_at')
        reject_if_too_far_future(ended_at, now=now, field='ended_at')
        if ended_at < occurred_at:
            raise ValidationError({'ended_at': 'End is before the start.'})
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, key, baby)
            if prior is not None:
                return prior, True
            event = _event_for_save(baby, event_id)
            other = open_sleep(baby)
            if (
                ended_at is None
                and other is not None
                and (event is None or other.pk != event.pk)
            ):
                raise ValidationError(
                    'This baby already has an open sleep. '
                    'End that one before clearing this end time.'
                )
            if event is None:
                event = Event(
                    baby=baby,
                    kind=Event.Kind.SLEEP,
                    occurred_at=occurred_at,
                    recorded_at=now,
                    notes=notes,
                    sleep_active=ended_at is None,
                    archive=_archive(occurred_at, ended_at),
                )
                _save_or_conflict(event, actor=actor)
            else:
                if event.kind != Event.Kind.SLEEP:
                    raise ValidationError('That entry is not a sleep.')
                _check_version(event, expected_version)
                _apply(event, occurred_at, ended_at, notes)
                _save_or_conflict(event, actor=actor, expected_version=event.version)
            _remember(actor, key, 'save', event)
            event.refresh_from_db()
            return event, False
    except IntegrityError as exc:
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        if _is_open_sleep_conflict(exc):
            raise ValidationError('A sleep is already running.') from exc
        raise


def _save_or_conflict(event, *, actor, expected_version=None):
    try:
        if expected_version is None:
            event.save(actor=actor)
        else:
            event.save(actor=actor, expected_version=expected_version)
    except ValidationError as exc:
        if _is_open_sleep_conflict(exc):
            raise ValidationError('A sleep is already running.') from exc
        raise


def _event_for_save(baby, event_id):
    if not event_id:
        return None
    event = Event.objects.filter(pk=event_id, baby=baby).first()
    if event is None:
        raise ValidationError('That sleep is no longer available.')
    return event


def _apply(event, start, end, notes):
    event.occurred_at = start
    event.notes = notes
    event.sleep_active = end is None
    event.archive = _archive(start, end)


def _archive(start, end):
    if end is None:
        return {'duration_seconds': '', 'ended_at': ''}
    return {
        'duration_seconds': max(int((end - start).total_seconds()), 0),
        'ended_at': end.isoformat(),
    }


def _notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes


def _check_version(event, expected_version):
    from tracker.exceptions import VersionConflict

    if expected_version is None or event.version != expected_version:
        raise VersionConflict(
            model_label=Event._meta.label,
            pk=event.pk,
            expected_version=expected_version if expected_version is not None else -1,
            current_version=event.version,
        )


def _lock_baby(baby):
    return BabyProfile.all_objects.select_for_update().get(pk=baby.pk)


def _replay(actor, key, baby):
    existing = (
        RequestKey.objects.filter(actor=actor, scope='sleep', key=key)
        .select_related('event')
        .first()
    )
    if existing is None:
        return None
    if existing.event_id is None or existing.event is None:
        raise ValidationError(
            {
                'idempotency_key': 'This request key was already used for a deleted entry.'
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


def _remember(actor, key, action, event):
    RequestKey.objects.create(
        actor=actor, scope='sleep', key=key, action=action, event=event
    )


def log_sleep_failure(exc: BaseException | None = None) -> None:
    if exc is not None:
        frames = '\n'.join(
            f'  {frame.filename}:{frame.lineno} in {frame.name}'
            for frame in traceback.extract_tb(exc.__traceback__)
        )
        logger.error('sleep save failed (%s)\n%s', type(exc).__name__, frames)
    else:
        logger.warning('sleep save failed')
