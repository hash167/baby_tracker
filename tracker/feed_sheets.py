"""Breast, bottle, solids, and combo sheets.

Timer totals stay on FeedingSession segments. Notes and food text stay
off telemetry.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from tracker.bottles import create_bottle, update_bottle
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

OPEN = (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)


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


def save_solids(
    *,
    actor,
    baby,
    foods: str,
    amount: str,
    reaction: str,
    occurred_at,
    notes: str,
    idempotency_key: str,
    event_id=None,
    expected_version: int | None = None,
    now=None,
):
    key = require_key(idempotency_key)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    now = now or timezone.now()
    reject_if_too_far_future(occurred_at, now=now)
    foods = (foods or '').strip()
    if not foods:
        raise ValidationError({'foods': 'Enter at least one food.'})
    if len(foods) > 500:
        raise ValidationError({'foods': 'Food text is limited to 500 characters.'})
    notes = _short_notes(notes)
    archive = {
        'foods': foods,
        'amount': (amount or '').strip()[:80],
        'reaction': (reaction or '').strip()[:200],
    }
    from tracker.extra_models import RequestKey

    prior = (
        RequestKey.objects.filter(actor=actor, scope='solids', key=key)
        .select_related('event')
        .first()
    )
    if prior is not None and prior.event_id:
        return prior.event, True
    if event_id:
        event = _kind(baby, event_id, Event.Kind.SOLIDS)
        event.occurred_at = occurred_at
        event.notes = notes
        event.archive = archive
        event.save(
            actor=actor,
            expected_version=expected_version
            if expected_version is not None
            else event.version,
        )
        RequestKey.objects.create(
            actor=actor, scope='solids', key=key, action='save', event=event
        )
        return event, False
    event = Event(
        baby=baby,
        kind=Event.Kind.SOLIDS,
        occurred_at=occurred_at,
        recorded_at=now,
        notes=notes,
        archive=archive,
    )
    event.save(actor=actor)
    RequestKey.objects.create(
        actor=actor, scope='solids', key=key, action='create', event=event
    )
    return event, False


def save_combo(
    *,
    actor,
    baby,
    occurred_at,
    left_seconds,
    right_seconds,
    bottle_type: str,
    volume: str,
    unit: str,
    notes: str,
    idempotency_key: str,
    now=None,
):
    """One breastfeed and one bottle that share a combo id."""
    require_key(idempotency_key)
    combo_id = uuid.uuid4().hex
    left, right = _seconds_pair(left_seconds, right_seconds)
    feed, _replay = create_manual_feed(
        actor=actor,
        baby=baby,
        occurred_at=occurred_at,
        left_seconds=left,
        right_seconds=right,
        start_side='',
        end_side='',
        notes=notes,
        idempotency_key=f'{idempotency_key}-feed',
        now=now,
    )
    bottle, _replay = create_bottle(
        actor=actor,
        baby=baby,
        bottle_type=bottle_type,
        volume=volume,
        unit=unit,
        occurred_at=occurred_at,
        notes=notes,
        idempotency_key=f'{idempotency_key}-bottle',
        now=now,
    )
    _stamp_combo(feed, combo_id, actor)
    _stamp_combo(bottle, combo_id, actor)
    return feed, bottle


def save_bottle_sheet(
    *,
    actor,
    baby,
    bottle_type: str,
    volume: str,
    unit: str,
    occurred_at,
    notes: str,
    idempotency_key: str,
    event_id=None,
    expected_version: int | None = None,
    now=None,
):
    if event_id:
        event = _kind(baby, event_id, Event.Kind.BOTTLE)
        update_bottle(
            actor=actor,
            event=event,
            expected_version=expected_version
            if expected_version is not None
            else event.version,
            bottle_type=bottle_type,
            volume=volume,
            unit=unit,
            occurred_at=occurred_at,
            notes=notes,
            now=now,
        )
        return event, False
    return create_bottle(
        actor=actor,
        baby=baby,
        bottle_type=bottle_type,
        volume=volume,
        unit=unit,
        occurred_at=occurred_at,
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
        if prior is not None and prior.event_id:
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


def _stamp_combo(event, combo_id, actor):
    archive = dict(event.archive or {})
    archive['combo_id'] = combo_id
    event.archive = archive
    event.save(actor=actor, expected_version=event.version)


def _feed(baby, event_id):
    return _kind(baby, event_id, Event.Kind.FEED)


def _kind(baby, event_id, kind):
    event = Event.objects.filter(pk=event_id, baby=baby, kind=kind).first()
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
