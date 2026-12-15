"""Breast, bottle, solids, and combo sheets."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import make_household
from tracker.bottles import last_bottle_ml
from tracker.feed_sheets import (
    press_side,
    save_bottle_sheet,
    save_breast,
    save_combo,
    save_solids,
)
from tracker.feeds import open_feed
from tracker.models import AuditEntry, Event

pytestmark = pytest.mark.django_db


def test_breast_timer_switches_sides_and_manual_minutes_save():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=5)
    left, _replay = press_side(
        actor=actor,
        baby=baby,
        side='left',
        idempotency_key='side-left',
        expected_version=None,
        now=start,
    )
    assert left.feed_state == 'active'
    assert left.start_side == 'left'
    switched, _replay = press_side(
        actor=actor,
        baby=baby,
        side='right',
        idempotency_key='side-right',
        expected_version=left.version,
        now=start + timedelta(minutes=2),
    )
    assert switched.feed_state == 'active'
    assert switched.end_side == 'right'
    assert open_feed(baby).pk == switched.pk
    paused, _replay = press_side(
        actor=actor,
        baby=baby,
        side='right',
        idempotency_key='side-pause',
        expected_version=switched.version,
        now=start + timedelta(minutes=3),
    )
    assert paused.feed_state == 'paused'
    saved, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=start,
        left_seconds=None,
        right_seconds=None,
        notes='timer nap',
        idempotency_key='side-save',
        now=start + timedelta(minutes=3),
    )
    assert saved.feed_state == 'finished'
    assert saved.notes == 'timer nap'
    assert open_feed(baby) is None
    manual, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=start - timedelta(hours=1),
        left_seconds=600,
        right_seconds=0,
        notes='typed',
        idempotency_key='manual-breast',
        now=start,
    )
    assert manual.feed_source == 'manual'
    assert manual.left_seconds == 600
    edited, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=manual.occurred_at,
        left_seconds=120,
        right_seconds=180,
        notes='edited',
        idempotency_key='edit-breast',
        event_id=manual.pk,
        expected_version=manual.version,
        now=start,
    )
    assert edited.pk == manual.pk
    assert edited.right_seconds == 180
    assert edited.history().filter(action=AuditEntry.Action.UPDATE).exists()
    edited.delete(actor=actor, expected_version=edited.version)
    edited.refresh_from_db()
    assert edited.deleted_at is not None


def test_bottle_last_amount_solids_and_combo():
    _household, baby, actor = make_household()
    when = timezone.now() - timedelta(minutes=30)
    first, _replay = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=when,
        notes='',
        idempotency_key='bottle-1',
        now=when,
    )
    assert last_bottle_ml(baby) == 90
    assert last_bottle_ml(baby, exclude=first.pk) is None
    second, _replay = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='breast_milk',
        volume='120',
        unit='ml',
        occurred_at=when + timedelta(minutes=10),
        notes='top up',
        idempotency_key='bottle-2',
        now=timezone.now(),
    )
    assert last_bottle_ml(baby, exclude=second.pk) == 90
    edited, _replay = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='3',
        unit='floz',
        occurred_at=second.occurred_at,
        notes='edited bottle',
        idempotency_key='bottle-edit',
        event_id=second.pk,
        expected_version=second.version,
        now=timezone.now(),
    )
    assert edited.notes == 'edited bottle'
    assert edited.archive['bottle_type'] == 'formula'
    solids, _replay = save_solids(
        actor=actor,
        baby=baby,
        foods='peas and rice',
        amount='2 tbsp',
        reaction='ate well',
        occurred_at=when,
        notes='',
        idempotency_key='solids-1',
        now=timezone.now(),
    )
    assert solids.kind == Event.Kind.SOLIDS
    assert solids.archive['foods'] == 'peas and rice'
    feed, bottle = save_combo(
        actor=actor,
        baby=baby,
        occurred_at=when - timedelta(hours=1),
        left_seconds=300,
        right_seconds=0,
        bottle_type='breast_milk',
        volume='60',
        unit='ml',
        notes='combo',
        idempotency_key='combo-1',
        now=timezone.now(),
    )
    assert feed.archive['combo_id'] == bottle.archive['combo_id']
    assert feed.left_seconds == 300
    assert bottle.archive['volume_ml']
