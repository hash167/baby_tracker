"""Pump sheet. Amounts, durations, and notes stay off telemetry.

An open pump uses the existing feed_state column and archive JSON. The baby
row lock keeps a second open pump from being inserted. Closing the sheet
does not call this module, so a running timer stays running.

Event writes go through `Event.save(actor=...)` so append-only audit rows
keep `actor_id` and `seq`.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.exceptions import VersionConflict
from tracker.extra_models import RequestKey
from tracker.models import BabyProfile, Event

logger = logging.getLogger(__name__)

OPEN = (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)
TARGETS = ('left', 'right', 'total')
MODES = ('sides', 'total')
MAX_PUMP_SECONDS = 24 * 60 * 60


def open_pump(baby):
    return (
        Event.objects.filter(
            baby=baby,
            kind=Event.Kind.PUMP,
            feed_state__in=OPEN,
        )
        .order_by('occurred_at')
        .first()
    )


def pump_elapsed(event, *, now=None):
    """Side and total seconds, including a side that is still running."""
    now = now or timezone.now()
    archive = _archive(event)
    left = _stored_seconds(archive, 'left_seconds', event.left_seconds)
    right = _stored_seconds(archive, 'right_seconds', event.right_seconds)
    total = _stored_seconds(archive, 'total_seconds', 0)
    running = archive.get('running') or ''
    since = _parse_stamp(archive.get('running_since'))
    if running and since is not None:
        extra = int((now - since).total_seconds())
        if extra < 0:
            extra = 0
        if running == 'left':
            left += extra
        elif running == 'right':
            right += extra
        elif running == 'total':
            total += extra
    return left, right, total, running


def shown_duration(event, *, now=None) -> int:
    left, right, total, running = pump_elapsed(event, now=now)
    archive = _archive(event)
    if (
        not running
        and event.totals_overridden
        and archive.get('duration_seconds') not in (None, '')
    ):
        return _stored_seconds(archive, 'duration_seconds', 0)
    return left + right + total


def press_pump(
    *,
    actor,
    baby,
    target: str,
    idempotency_key: str,
    expected_version: int | None,
    now=None,
):
    """Start, pause, or move the one running pump timer."""
    if target not in TARGETS:
        raise ValidationError({'side': 'Choose left, right, or total.'})
    key = require_key(idempotency_key)
    now = now or timezone.now()
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, key, baby)
            if prior is not None:
                return prior, True
            session = open_pump(baby)
            if session is None:
                if expected_version is not None:
                    raise VersionConflict(
                        model_label=Event._meta.label,
                        pk=0,
                        expected_version=expected_version,
                        current_version=0,
                    )
                session = _start(actor, baby, target, now)
                _remember(actor, key, 'press', session)
                return session, False
            _expect(session, expected_version)
            running = _archive(session).get('running') or ''
            if running == target:
                _pause(session, actor, now)
            else:
                _move(session, actor, target, now)
            _remember(actor, key, 'press', session)
            session.refresh_from_db()
            return session, False
    except IntegrityError:
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        raise


def set_pump_mode(
    *,
    actor,
    baby,
    mode: str,
    idempotency_key: str,
    expected_version: int | None,
    now=None,
):
    """Pause a running timer and remember the mode. Does not create a pump."""
    if mode not in MODES:
        raise ValidationError({'mode': 'Choose left/right or total.'})
    key = require_key(idempotency_key)
    now = now or timezone.now()
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, key, baby)
            if prior is not None:
                return prior, True
            session = open_pump(baby)
            if session is None:
                return None, False
            _expect(session, expected_version)
            if _archive(session).get('running'):
                _pause(session, actor, now)
            archive = _archive(session)
            archive['mode'] = mode
            session.archive = archive
            session.save(actor=actor, expected_version=session.version)
            _remember(actor, key, 'mode', session)
            session.refresh_from_db()
            return session, False
    except IntegrityError:
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        raise


def save_pump(
    *,
    actor,
    baby,
    occurred_at,
    mode: str,
    notes: str,
    left_ml,
    right_ml,
    total_ml,
    total_seconds,
    idempotency_key: str,
    event_id=None,
    expected_version: int | None = None,
    now=None,
):
    """Finish a running timer or store a manual pump. Notes stay on the row."""
    if mode not in MODES:
        mode = 'sides'
    key = require_key(idempotency_key)
    now = now or timezone.now()
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    notes = _notes(notes)
    left_amount = _ml(left_ml, 'left_ml')
    right_amount = _ml(right_ml, 'right_ml')
    total_amount = _ml(total_ml, 'total_ml')
    duration = _duration(total_seconds)
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, key, baby)
            if prior is not None:
                return prior, True
            session = open_pump(baby)
            if event_id and (session is None or str(session.pk) != str(event_id)):
                event = _pump(baby, event_id)
                _expect(event, expected_version)
                _write_finished(
                    event,
                    actor,
                    occurred_at=occurred_at,
                    mode=mode,
                    notes=notes,
                    left_ml=left_amount,
                    right_ml=right_amount,
                    total_ml=total_amount,
                    total_seconds=duration,
                    now=now,
                    finish=False,
                )
                _remember(actor, key, 'save', event)
                event.refresh_from_db()
                return event, False
            if (
                session is not None
                and _archive(session).get('running')
                and duration is None
                and (not event_id or str(session.pk) == str(event_id))
            ):
                _expect(session, expected_version)
                _write_open(
                    session,
                    actor,
                    occurred_at=occurred_at,
                    mode=mode,
                    notes=notes,
                    left_ml=left_amount,
                    right_ml=right_amount,
                    total_ml=total_amount,
                )
                _remember(actor, key, 'save', session)
                session.refresh_from_db()
                return session, False
            if session is not None and (
                not event_id or str(session.pk) == str(event_id)
            ):
                _expect(session, expected_version)
                _write_finished(
                    session,
                    actor,
                    occurred_at=occurred_at,
                    mode=mode,
                    notes=notes,
                    left_ml=left_amount,
                    right_ml=right_amount,
                    total_ml=total_amount,
                    total_seconds=duration,
                    now=now,
                    finish=True,
                )
                _remember(actor, key, 'save', session)
                session.refresh_from_db()
                return session, False
            event = Event(
                baby=baby,
                kind=Event.Kind.PUMP,
                feed_state=Event.FeedState.FINISHED,
                feed_source=Event.FeedSource.MANUAL,
                occurred_at=occurred_at,
                recorded_at=now,
                feed_ended_at=occurred_at,
                notes=notes,
            )
            _apply_amounts(
                event,
                mode=mode,
                left_ml=left_amount,
                right_ml=right_amount,
                total_ml=total_amount,
                total_seconds=0 if duration is None else duration,
                overridden=duration is not None,
            )
            seconds = max(shown_duration(event, now=now), 0)
            event.feed_ended_at = occurred_at + timedelta(seconds=seconds)
            event.save(actor=actor)
            _remember(actor, key, 'save', event)
            return event, False
    except IntegrityError:
        prior = _replay(actor, key, baby)
        if prior is not None:
            return prior, True
        raise


def log_pump_failure() -> None:
    logger.warning('pump save failed')


def _start(actor, baby, target, now):
    mode = 'total' if target == 'total' else 'sides'
    event = Event(
        baby=baby,
        kind=Event.Kind.PUMP,
        feed_state=Event.FeedState.ACTIVE,
        feed_source=Event.FeedSource.TIMER,
        occurred_at=now,
        recorded_at=now,
        start_side='' if target == 'total' else target,
        end_side='' if target == 'total' else target,
        left_seconds=0,
        right_seconds=0,
        archive={
            'mode': mode,
            'running': target,
            'running_since': now.isoformat(),
            'left_seconds': 0,
            'right_seconds': 0,
            'total_seconds': 0,
            'volume_ml': None,
            'total': None,
        },
    )
    event.save(actor=actor)
    return event


def _pause(session, actor, now):
    _freeze(session, now)
    archive = _archive(session)
    archive['running'] = ''
    archive['running_since'] = None
    session.archive = archive
    session.feed_state = Event.FeedState.PAUSED
    session.save(actor=actor, expected_version=session.version)


def _move(session, actor, target, now):
    _freeze(session, now)
    archive = _archive(session)
    archive['mode'] = 'total' if target == 'total' else 'sides'
    archive['running'] = target
    archive['running_since'] = now.isoformat()
    session.archive = archive
    session.feed_state = Event.FeedState.ACTIVE
    if target in Event.Side.values:
        session.end_side = target
        if not session.start_side:
            session.start_side = target
    session.save(actor=actor, expected_version=session.version)


def _freeze(session, now):
    left, right, total, _running = pump_elapsed(session, now=now)
    archive = _archive(session)
    archive['left_seconds'] = left
    archive['right_seconds'] = right
    archive['total_seconds'] = total
    session.archive = archive
    session.left_seconds = left
    session.right_seconds = right


def _write_open(
    event,
    actor,
    *,
    occurred_at,
    mode,
    notes,
    left_ml,
    right_ml,
    total_ml,
):
    """Store edits on a pump whose timer is still running."""
    archive = _archive(event)
    running = archive.get('running') or ''
    since = archive.get('running_since')
    if running == 'total':
        mode = 'total'
    elif running in ('left', 'right'):
        mode = 'sides'
    event.occurred_at = occurred_at
    event.notes = notes
    event.feed_state = Event.FeedState.ACTIVE
    if mode == 'total':
        volume = total_ml
        archive['left_ml'] = None
        archive['right_ml'] = None
    else:
        volume = _sum_ml(left_ml, right_ml)
        archive['left_ml'] = left_ml
        archive['right_ml'] = right_ml
        archive['left'] = _measurement(left_ml)
        archive['right'] = _measurement(right_ml)
    archive['mode'] = mode
    archive['running'] = running
    archive['running_since'] = since
    archive['volume_ml'] = volume
    archive['total'] = (
        None if volume is None else {'amount': volume, 'unit': 'ml', 'ml': volume}
    )
    event.archive = archive
    event.save(actor=actor, expected_version=event.version)


def _write_finished(
    event,
    actor,
    *,
    occurred_at,
    mode,
    notes,
    left_ml,
    right_ml,
    total_ml,
    total_seconds,
    now,
    finish,
):
    if finish or event.feed_state in OPEN:
        _freeze(event, now)
        event.feed_state = Event.FeedState.FINISHED
    event.occurred_at = occurred_at
    event.notes = notes
    _apply_amounts(
        event,
        mode=mode,
        left_ml=left_ml,
        right_ml=right_ml,
        total_ml=total_ml,
        total_seconds=total_seconds,
        overridden=total_seconds is not None,
    )
    seconds = max(shown_duration(event, now=now), 0)
    event.feed_ended_at = occurred_at + timedelta(seconds=seconds)
    event.save(actor=actor, expected_version=event.version)


def _apply_amounts(
    event,
    *,
    mode,
    left_ml,
    right_ml,
    total_ml,
    total_seconds,
    overridden,
):
    archive = _archive(event)
    keep_override = (
        total_seconds is None
        and event.totals_overridden
        and archive.get('duration_seconds') not in (None, '')
    )
    previous_mode = archive.get('mode')
    previous_volume = archive.get('volume_ml')
    left = _stored_seconds(archive, 'left_seconds', event.left_seconds)
    right = _stored_seconds(archive, 'right_seconds', event.right_seconds)
    stored_total = _stored_seconds(archive, 'total_seconds', 0)
    elapsed_total = left + right + stored_total
    archive['mode'] = mode
    archive['running'] = ''
    archive['running_since'] = None
    if mode == 'total':
        if total_ml is not None:
            volume = total_ml
        elif previous_mode == 'sides' or (left_ml is not None or right_ml is not None):
            fallback = _sum_ml(left_ml, right_ml)
            volume = fallback if fallback is not None else previous_volume
        else:
            volume = None
        archive['left_ml'] = None
        archive['right_ml'] = None
        archive['left'] = None
        archive['right'] = None
        if total_seconds is not None:
            seconds = total_seconds
        elif keep_override:
            seconds = _stored_seconds(archive, 'duration_seconds', 0)
        else:
            seconds = elapsed_total
        archive['left_seconds'] = 0
        archive['right_seconds'] = 0
        archive['total_seconds'] = seconds
        archive['duration_seconds'] = seconds
        event.left_seconds = 0
        event.right_seconds = 0
    else:
        side_sum = _sum_ml(left_ml, right_ml)
        had_sides = (
            archive.get('left_ml') is not None or archive.get('right_ml') is not None
        )
        if side_sum is not None:
            volume = side_sum
        elif total_ml is not None:
            volume = total_ml
        elif previous_mode == 'total' or not had_sides:
            volume = previous_volume
        else:
            volume = None
        archive['left_ml'] = left_ml
        archive['right_ml'] = right_ml
        if total_seconds is not None:
            seconds = total_seconds
        elif keep_override:
            seconds = _stored_seconds(archive, 'duration_seconds', 0)
        else:
            seconds = elapsed_total
        archive['duration_seconds'] = seconds
        event.left_seconds = left
        event.right_seconds = right
    archive['volume_ml'] = volume
    archive['total'] = (
        None if volume is None else {'amount': volume, 'unit': 'ml', 'ml': volume}
    )
    if mode == 'sides':
        archive['left'] = _measurement(left_ml)
        archive['right'] = _measurement(right_ml)
    event.archive = archive
    event.totals_overridden = bool(overridden or keep_override)
    if event.feed_state not in OPEN:
        event.feed_state = Event.FeedState.FINISHED
        event.feed_source = event.feed_source or Event.FeedSource.MANUAL


def _measurement(amount):
    if amount is None:
        return None
    return {'amount': amount, 'unit': 'ml', 'ml': amount}


def _sum_ml(left, right):
    if left is None and right is None:
        return None
    return (left or 0) + (right or 0)


def _ml(value, field):
    if value is None:
        return None
    text = str(value).strip()
    if text == '':
        return None
    try:
        number = float(text)
    except ValueError as exc:
        raise ValidationError({field: 'Enter a volume or leave it blank.'}) from exc
    if not math.isfinite(number):
        raise ValidationError({field: 'Enter a finite volume or leave it blank.'})
    if number < 0:
        raise ValidationError({field: 'Volume cannot be negative.'})
    return number


def _duration(value):
    if value is None or value == '':
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {'total_minutes': 'Enter hours and minutes as whole numbers.'}
        ) from exc
    if seconds < 0:
        raise ValidationError({'total_minutes': 'Duration cannot be negative.'})
    if seconds > MAX_PUMP_SECONDS:
        raise ValidationError({'total_minutes': 'Duration cannot exceed 24 hours.'})
    return seconds


def _notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes


def _archive(event) -> dict:
    return dict(event.archive) if isinstance(event.archive, dict) else {}


def _stored_seconds(archive, key, fallback) -> int:
    raw = archive.get(key)
    if raw in (None, ''):
        raw = fallback
    if raw in (None, '') or isinstance(raw, bool):
        return 0
    if not isinstance(raw, (int, float, str)):
        return 0
    try:
        number = int(raw)
    except ValueError:
        return 0
    return number if number > 0 else 0


def _parse_stamp(value):
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        return None
    return parsed


def _pump(baby, event_id):
    event = Event.objects.filter(pk=event_id, baby=baby, kind=Event.Kind.PUMP).first()
    if event is None:
        raise ValidationError({'event_id': 'That pump was not found.'})
    return event


def _expect(event, expected_version):
    if expected_version is None or event.version != expected_version:
        raise VersionConflict(
            model_label=Event._meta.label,
            pk=event.pk,
            expected_version=expected_version or -1,
            current_version=event.version,
        )


def _lock_baby(baby):
    return BabyProfile.all_objects.select_for_update().get(pk=baby.pk)


def _replay(actor, key, baby):
    existing = (
        RequestKey.objects.filter(actor=actor, scope='pump', key=key)
        .select_related('event')
        .first()
    )
    if existing is None:
        return None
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


def _remember(actor, key, action, event):
    RequestKey.objects.create(
        actor=actor,
        scope='pump',
        key=key,
        action=action,
        event=event,
    )
