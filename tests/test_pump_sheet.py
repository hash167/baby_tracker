"""Pump sheet timers, amounts, and edits."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import make_household
from tracker.models import Event
from tracker.pumps import open_pump, press_pump, save_pump

pytestmark = pytest.mark.django_db


def test_side_timers_sum_amounts_and_closing_is_not_a_save():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=5)
    left, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='pump-left',
        expected_version=None,
        now=start,
    )
    assert left.feed_state == 'active'
    assert open_pump(baby).pk == left.pk
    right, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='right',
        idempotency_key='pump-right',
        expected_version=left.version,
        now=start + timedelta(seconds=60),
    )
    assert right.archive['running'] == 'right'
    assert right.archive['left_seconds'] == 60
    paused, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='right',
        idempotency_key='pump-pause',
        expected_version=right.version,
        now=start + timedelta(seconds=90),
    )
    assert paused.feed_state == 'paused'
    assert open_pump(baby).pk == paused.pk
    saved, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='kept on the row',
        left_ml='30',
        right_ml='50',
        total_ml='',
        total_seconds=None,
        idempotency_key='pump-save',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(seconds=90),
    )
    assert saved.feed_state == 'finished'
    assert saved.notes == 'kept on the row'
    assert saved.archive['volume_ml'] == 80
    assert saved.left_seconds == 60
    assert saved.right_seconds == 30
    assert open_pump(baby) is None


def test_total_timer_and_edit(caplog):
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=2)
    running, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='total',
        idempotency_key='pump-total',
        expected_version=None,
        now=start,
    )
    assert running.archive['mode'] == 'total'
    paused, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='total',
        idempotency_key='pump-total-pause',
        expected_version=running.version,
        now=start + timedelta(seconds=45),
    )
    assert paused.archive['total_seconds'] == 45
    assert paused.archive['running'] == ''
    caplog.set_level(logging.WARNING)
    saved, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='total',
        notes='not for telemetry',
        left_ml='',
        right_ml='',
        total_ml='40',
        total_seconds=None,
        idempotency_key='pump-total-save',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(seconds=45),
    )
    assert 'not for telemetry' not in caplog.text
    assert saved.archive['volume_ml'] == 40
    edited, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='total',
        notes='',
        left_ml='',
        right_ml='',
        total_ml='55',
        total_seconds=120,
        idempotency_key='pump-edit',
        event_id=saved.pk,
        expected_version=saved.version,
        now=timezone.now(),
    )
    assert edited.pk == saved.pk
    assert edited.archive['volume_ml'] == 55
    assert edited.archive['duration_seconds'] == 120
    assert Event.objects.filter(baby=baby, kind=Event.Kind.PUMP).count() == 1
