"""Save keeps a running timer running and stores the edits."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.feed_sheets import press_side, save_breast
from tracker.feeds import open_feed
from tracker.models import AuditEntry, Event
from tracker.pumps import open_pump, press_pump, save_pump
from tracker.sleeps import open_sleep

pytestmark = pytest.mark.django_db


def test_save_keeps_a_running_breast_timer_and_a_paused_one_finishes():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=4)
    running, _replay = press_side(
        actor=actor,
        baby=baby,
        side='left',
        idempotency_key='breast-run',
        expected_version=None,
        now=start,
    )
    saved, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=start - timedelta(minutes=2),
        left_seconds=None,
        right_seconds=None,
        notes='still going',
        idempotency_key='breast-save-open',
        event_id=running.pk,
        expected_version=running.version,
        now=start + timedelta(minutes=1),
    )
    assert saved.pk == running.pk
    assert saved.feed_state == 'active'
    assert saved.notes == 'still going'
    assert saved.occurred_at == start - timedelta(minutes=2)
    assert open_feed(baby).pk == saved.pk
    assert saved.segments.filter(ended_at__isnull=True).exists()
    paused, _replay = press_side(
        actor=actor,
        baby=baby,
        side='left',
        idempotency_key='breast-pause',
        expected_version=saved.version,
        now=start + timedelta(minutes=2),
    )
    assert paused.feed_state == 'paused'
    finished, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=start,
        left_seconds=None,
        right_seconds=None,
        notes='done',
        idempotency_key='breast-save-paused',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(minutes=2),
    )
    assert finished.feed_state == 'finished'
    assert open_feed(baby) is None


def test_save_keeps_a_running_pump_and_a_paused_one_finishes():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=3)
    running, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='pump-run',
        expected_version=None,
        now=start,
    )
    saved, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start - timedelta(minutes=1),
        mode='sides',
        notes='still pumping',
        left_ml='40',
        right_ml='',
        total_ml='',
        total_seconds=None,
        idempotency_key='pump-save-open',
        event_id=running.pk,
        expected_version=running.version,
        now=start + timedelta(seconds=30),
    )
    assert saved.feed_state == 'active'
    assert saved.archive['running'] == 'left'
    assert saved.archive['volume_ml'] == 40
    assert saved.notes == 'still pumping'
    assert open_pump(baby).pk == saved.pk
    paused, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='pump-pause-after',
        expected_version=saved.version,
        now=start + timedelta(seconds=40),
    )
    finished, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='done',
        left_ml='40',
        right_ml='10',
        total_ml='',
        total_seconds=None,
        idempotency_key='pump-save-paused',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(seconds=40),
    )
    assert finished.feed_state == 'finished'
    assert finished.archive['running'] == ''
    assert open_pump(baby) is None


def test_http_save_keeps_a_running_sleep(client):
    household, _baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_save_parent'
    )
    login(client, parent)
    start = timezone.now() - timedelta(minutes=20)
    started = client.post(
        '/sleeps/',
        {
            'action': 'start',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'http-sleep-start',
        },
        HTTP_HX_REQUEST='true',
    )
    assert b'Stop Timer' in started.content
    event = open_sleep(Event.objects.get().baby)
    saved = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': (start - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M'),
            'ended_at': '',
            'notes': 'still asleep',
            'idempotency_key': 'http-sleep-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    assert b'Saved Sleep' in saved.content
    assert saved.headers['HX-Trigger'].find('close-sleep') != -1
    event.refresh_from_db()
    assert event.sleep_active is True
    assert event.notes == 'still asleep'
    assert 'still asleep' not in saved.content.decode()
    assert open_sleep(event.baby).pk == event.pk
    assert event.history().filter(action=AuditEntry.Action.UPDATE).exists()
    stopped = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'version': event.version,
            'idempotency_key': 'http-sleep-stop',
        },
        HTTP_HX_REQUEST='true',
    )
    assert b'Stop Timer' not in stopped.content
    event.refresh_from_db()
    assert event.sleep_active is False
