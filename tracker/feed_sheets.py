"""Breastfeed sheet actions.

Bottle, solids, and combo sheets land in a later stacked PR. Timer totals
stay on FeedingSegment rows. Notes stay off telemetry.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.exceptions import DeletedRecord, VersionConflict
from tracker.feeds import (
    _close_open_segment,
    _lock_baby,
    _manual_durations,
    _remember,
    _replay,
    apply_timer,
    create_manual_feed,
    current_side,
    open_feed,
    segment_seconds,
)
from tracker.models import Event


def press_side(
    *,
    actor,
    baby,
    side: str,
    idempotency_key: str,
    expected_version: int | None,
    requested_action: str | None = None,
    now=None,
):
    """Start this side, pause it, or move the running timer onto it."""
    if side not in Event.Side.values:
        raise ValidationError({'side': 'Choose left or right.'})
    session = open_feed(baby)
    if session is None:
        if requested_action == 'pause' or expected_version is not None:
            raise VersionConflict(
                model_label=Event._meta.label,
                pk=baby.pk,
                expected_version=expected_version
                if expected_version is not None
                else -1,
                current_version=0,
            )
        return apply_timer(
            actor=actor,
            baby=baby,
            action='start',
            side=side,
            idempotency_key=idempotency_key,
            expected_version=None,
            now=now,
        )
    running = current_side(session)
    if session.feed_state == Event.FeedState.ACTIVE and running == side:
        action = 'pause'
    elif session.feed_state == Event.FeedState.ACTIVE:
        action = 'switch'
        side = ''
    else:
        action = 'resume'
    return apply_timer(
        actor=actor,
        baby=baby,
        action=action,
        side=side,
        idempotency_key=idempotency_key,
        expected_version=expected_version,
        now=now,
    )


def save_breast(
    *,
    actor,
    baby,
    occurred_at,
    left_seconds,
    right_seconds,
    notes: str,
    idempotency_key: str,
    event_id=None,
    expected_version: int | None = None,
    now=None,
):
    """Keep an active timer running, or finish a paused or manual feed."""
    now = now or timezone.now()
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    typed = left_seconds is not None or right_seconds is not None
    session = open_feed(baby)
    if (
        session is not None
        and session.feed_state == Event.FeedState.ACTIVE
        and (not event_id or str(session.pk) == str(event_id))
    ):
        if expected_version is None:
            raise VersionConflict(
                model_label=Event._meta.label,
                pk=session.pk,
                expected_version=-1,
                current_version=session.version,
            )
        if typed:
            raise ValidationError('Pause the timer before editing side durations.')
        return _keep_running_breast(
            actor=actor,
            baby=baby,
            session=session,
            occurred_at=occurred_at,
            notes=notes,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )
    if event_id and (session is None or str(session.pk) != str(event_id)):
        return _update_existing_breast(
            actor=actor,
            baby=baby,
            event_id=event_id,
            occurred_at=occurred_at,
            left_seconds=left_seconds,
            right_seconds=right_seconds,
            typed=typed,
            notes=notes,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
        )
    if session is not None:
        return _finish_open_breast(
            actor=actor,
            baby=baby,
            occurred_at=occurred_at,
            left_seconds=left_seconds,
            right_seconds=right_seconds,
            typed=typed,
            notes=notes,
            idempotency_key=idempotency_key,
            expected_version=expected_version,
            now=now,
        )
    left, right = _seconds_pair(left_seconds, right_seconds)
    side = Event.Side.LEFT if left >= right else Event.Side.RIGHT
    return create_manual_feed(
        actor=actor,
        baby=baby,
        occurred_at=occurred_at,
        left_seconds=left,
        right_seconds=right,
        start_side=side,
        end_side=side,
        notes=notes,
        idempotency_key=idempotency_key,
        now=now,
    )


def _update_existing_breast(
    *,
    actor,
    baby,
    event_id,
    occurred_at,
    left_seconds,
    right_seconds,
    typed: bool,
    notes: str,
    idempotency_key: str,
    expected_version: int | None,
):
    key = require_key(idempotency_key)
    notes = _short_notes(notes)
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, 'feed', key, baby)
            if prior is not None:
                return prior, True
            event = _feed(baby, event_id)
            if event.deleted_at is not None:
                raise DeletedRecord(model_label=Event._meta.label, pk=event.pk)
            if expected_version is None or event.version != expected_version:
                raise VersionConflict(
                    model_label=Event._meta.label,
                    pk=event.pk,
                    expected_version=expected_version
                    if expected_version is not None
                    else -1,
                    current_version=event.version,
                )
            start_changed = occurred_at.replace(
                second=0, microsecond=0
            ) != event.occurred_at.replace(second=0, microsecond=0)
            event.notes = notes
            if typed:
                left, right = _manual_durations(
                    *_seconds_pair(left_seconds, right_seconds)
                )
                event.left_seconds = left
                event.right_seconds = right
                event.totals_overridden = True
                if start_changed:
                    event.occurred_at = occurred_at
                event.feed_ended_at = event.occurred_at + timedelta(
                    seconds=left + right
                )
            elif start_changed:
                delta = occurred_at - event.occurred_at
                event.occurred_at = occurred_at
                if event.feed_ended_at is not None:
                    event.feed_ended_at = event.feed_ended_at + delta
            event.save(actor=actor, expected_version=event.version)
            _remember(actor, 'feed', key, 'save', event)
            event.refresh_from_db()
            return event, False
    except IntegrityError:
        prior = _replay(actor, 'feed', key, baby)
        if prior is not None:
            return prior, True
        raise


def _finish_open_breast(
    *,
    actor,
    baby,
    occurred_at,
    left_seconds,
    right_seconds,
    typed: bool,
    notes: str,
    idempotency_key: str,
    expected_version: int | None,
    now,
):
    key = require_key(idempotency_key)
    notes = _short_notes(notes)
    typed_pair = None
    if typed:
        typed_pair = _manual_durations(*_seconds_pair(left_seconds, right_seconds))
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, 'feed', key, baby)
            if prior is not None:
                return prior, True
            session = open_feed(baby)
            if session is None:
                raise ValidationError('There is no active feed.')
            if expected_version is None or session.version != expected_version:
                raise VersionConflict(
                    model_label=Event._meta.label,
                    pk=session.pk,
                    expected_version=expected_version
                    if expected_version is not None
                    else -1,
                    current_version=session.version,
                )
            if session.feed_state == Event.FeedState.ACTIVE and typed:
                raise ValidationError('Pause the timer before editing side durations.')
            _close_open_segment(session, now)
            if typed_pair is not None:
                left, right = typed_pair
                overridden = True
                session.occurred_at = occurred_at
                session.feed_ended_at = occurred_at + timedelta(seconds=left + right)
            else:
                left, right = segment_seconds(session, now=now)
                if left + right == 0:
                    if session.end_side == Event.Side.RIGHT:
                        right = 1
                    else:
                        left = 1
                overridden = False
                start_changed = occurred_at.replace(
                    second=0, microsecond=0
                ) != session.occurred_at.replace(second=0, microsecond=0)
                if start_changed:
                    session.occurred_at = occurred_at
                last_segment = (
                    session.segments.filter(ended_at__isnull=False)
                    .order_by('-ended_at')
                    .first()
                )
                end_time = (
                    last_segment.ended_at
                    if last_segment is not None and last_segment.ended_at > now
                    else now
                )
                if end_time < session.occurred_at:
                    end_time = session.occurred_at
                session.feed_ended_at = end_time
            session.feed_state = Event.FeedState.FINISHED
            session.left_seconds = left
            session.right_seconds = right
            session.totals_overridden = overridden
            session.notes = notes
            session.save(actor=actor, expected_version=session.version)
            _remember(actor, 'feed', key, 'save', session)
            session.refresh_from_db()
            return session, False
    except IntegrityError:
        prior = _replay(actor, 'feed', key, baby)
        if prior is not None:
            return prior, True
        raise


def _keep_running_breast(
    *,
    actor,
    baby,
    session,
    occurred_at,
    notes,
    idempotency_key,
    expected_version,
):
    """Store start time and notes. Leave the open side running."""
    key = require_key(idempotency_key)
    notes = _short_notes(notes)
    try:
        with transaction.atomic():
            _lock_baby(baby)
            prior = _replay(actor, 'feed', key, baby)
            if prior is not None:
                return prior, True
            session.refresh_from_db()
            if session.deleted_at is not None:
                raise DeletedRecord(model_label=Event._meta.label, pk=session.pk)
            if session.version != expected_version:
                raise VersionConflict(
                    model_label=Event._meta.label,
                    pk=session.pk,
                    expected_version=expected_version,
                    current_version=session.version,
                )
            if session.feed_state != Event.FeedState.ACTIVE:
                raise ValidationError('The feed is not running.')
            session.notes = notes
            start_changed = occurred_at.replace(
                second=0, microsecond=0
            ) != session.occurred_at.replace(second=0, microsecond=0)
            if start_changed:
                earliest = session.segments.order_by('started_at').first()
                if earliest is not None and occurred_at > earliest.started_at:
                    raise ValidationError(
                        {'occurred_at': 'Start time cannot be after the first segment.'}
                    )
                session.occurred_at = occurred_at
            session.save(actor=actor, expected_version=session.version)
            _remember(actor, 'feed', key, 'save', session)
            session.refresh_from_db()
            return session, False
    except IntegrityError:
        prior = _replay(actor, 'feed', key, baby)
        if prior is not None:
            return prior, True
        raise


def _feed(baby, event_id):
    event = Event.all_objects.filter(
        pk=event_id, baby=baby, kind=Event.Kind.FEED
    ).first()
    if event is None:
        raise ValidationError('That entry is no longer available.')
    return event


def _seconds_pair(left, right):
    left_seconds = 0 if left is None else int(left)
    right_seconds = 0 if right is None else int(right)
    if left_seconds < 0 or right_seconds < 0:
        raise ValidationError('Minutes cannot be negative.')
    return left_seconds, right_seconds


def _short_notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes
