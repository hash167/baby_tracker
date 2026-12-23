"""Breastfeed sheet actions.

Bottle, solids, and combo sheets land in a later stacked PR. Timer totals
stay on FeedingSegment rows. Notes stay off telemetry.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.exceptions import VersionConflict
from tracker.extra_models import RequestKey
from tracker.feeds import (
    apply_timer,
    create_manual_feed,
    current_side,
    open_feed,
    update_feed_totals,
)
from tracker.models import BabyProfile, Event


def press_side(
    *,
    actor,
    baby,
    side: str,
    idempotency_key: str,
    expected_version: int | None,
    now=None,
):
    """Start this side, pause it, or move the running timer onto it."""
    if side not in Event.Side.values:
        raise ValidationError({'side': 'Choose left or right.'})
    session = open_feed(baby)
    if session is None:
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
        expected_version=session.version
        if expected_version is None
        else expected_version,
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
        return _keep_running_breast(
            actor=actor,
            baby=baby,
            session=session,
            occurred_at=occurred_at,
            notes=notes,
            idempotency_key=idempotency_key,
            expected_version=expected_version
            if expected_version is not None
            else session.version,
        )
    if event_id and (session is None or str(session.pk) != str(event_id)):
        event = _feed(baby, event_id)
        left, right = _typed_or_stored(event, left_seconds, right_seconds, typed)
        update_feed_totals(
            actor=actor,
            event=event,
            expected_version=expected_version
            if expected_version is not None
            else event.version,
            left_seconds=left,
            right_seconds=right,
            notes=notes,
            occurred_at=occurred_at,
        )
        event.feed_ended_at = occurred_at + timedelta(seconds=left + right)
        event.save(actor=actor, expected_version=event.version)
        return event, False
    if session is not None:
        finished, replay = apply_timer(
            actor=actor,
            baby=baby,
            action='finish',
            side='',
            idempotency_key=idempotency_key,
            expected_version=session.version,
            now=now,
        )
        if replay:
            return finished, True
        if typed:
            left, right = _seconds_pair(left_seconds, right_seconds)
        else:
            left = int(finished.left_seconds or 0)
            right = int(finished.right_seconds or 0)
            if left + right == 0:
                if finished.end_side == Event.Side.RIGHT:
                    right = 1
                else:
                    left = 1
        update_feed_totals(
            actor=actor,
            event=finished,
            expected_version=finished.version,
            left_seconds=left,
            right_seconds=right,
            notes=notes,
            occurred_at=occurred_at,
        )
        finished.feed_ended_at = occurred_at + timedelta(seconds=left + right)
        finished.save(actor=actor, expected_version=finished.version)
        return finished, False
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
    with transaction.atomic():
        BabyProfile.all_objects.select_for_update().get(pk=baby.pk)
        prior = (
            RequestKey.objects.filter(actor=actor, scope='feed', key=key)
            .select_related('event')
            .first()
        )
        if prior is not None:
            if prior.event_id is None or prior.event is None:
                raise ValidationError(
                    {
                        'idempotency_key': (
                            'This request key was already used for a deleted entry.'
                        )
                    }
                )
            if (
                prior.event.household_id != baby.household_id
                or prior.event.baby_id != baby.pk
            ):
                raise ValidationError(
                    {
                        'idempotency_key': (
                            'This request key belongs to a different baby.'
                        )
                    }
                )
            return prior.event, True
        session.refresh_from_db()
        if session.feed_state != Event.FeedState.ACTIVE:
            raise ValidationError('The feed is not running.')
        if session.version != expected_version:
            raise VersionConflict(
                model_label=Event._meta.label,
                pk=session.pk,
                expected_version=expected_version,
                current_version=session.version,
            )
        session.notes = notes
        session.occurred_at = occurred_at
        session.save(actor=actor, expected_version=session.version)
        RequestKey.objects.create(
            actor=actor, scope='feed', key=key, action='save', event=session
        )
        session.refresh_from_db()
        return session, False


def _feed(baby, event_id):
    event = Event.objects.filter(pk=event_id, baby=baby, kind=Event.Kind.FEED).first()
    if event is None:
        raise ValidationError('That entry is no longer available.')
    return event


def _seconds_pair(left, right):
    left_seconds = 0 if left is None else int(left)
    right_seconds = 0 if right is None else int(right)
    if left_seconds < 0 or right_seconds < 0:
        raise ValidationError('Minutes cannot be negative.')
    return left_seconds, right_seconds


def _typed_or_stored(event, left, right, typed):
    if not typed:
        return int(event.left_seconds or 0), int(event.right_seconds or 0)
    return _seconds_pair(left, right)


def _short_notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes
