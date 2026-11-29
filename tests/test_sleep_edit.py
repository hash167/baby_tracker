"""Editing a saved sleep's end time."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.exceptions import VersionConflict
from tracker.extra_models import Role
from tracker.models import AuditEntry, Event
from tracker.sleeps import open_sleep, save_sleep, start_sleep

pytestmark = pytest.mark.django_db


def _save(actor, baby, start, end, key):
    return save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=end,
        notes='nap',
        idempotency_key=key,
        now=end or start,
    )


def test_add_change_and_clear_the_end_of_a_saved_sleep():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(hours=3)
    active, _replay = start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        idempotency_key='edit-start',
        now=start,
    )
    ended = start + timedelta(minutes=40)
    added, _replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=ended,
        notes='nap',
        idempotency_key='edit-add-end',
        expected_version=active.version,
        event_id=active.pk,
        now=ended,
    )
    assert added.sleep_active is False
    assert added.archive['duration_seconds'] == 40 * 60
    changed_end = start + timedelta(minutes=55)
    changed, _replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=changed_end,
        notes='nap',
        idempotency_key='edit-change-end',
        expected_version=added.version,
        event_id=added.pk,
        now=changed_end,
    )
    assert changed.archive['duration_seconds'] == 55 * 60
    assert changed.history().filter(action=AuditEntry.Action.UPDATE).exists()
    cleared, _replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=None,
        notes='nap',
        idempotency_key='edit-clear-end',
        expected_version=changed.version,
        event_id=changed.pk,
        now=changed_end,
    )
    assert cleared.sleep_active is True
    assert open_sleep(baby).pk == cleared.pk


def test_end_before_start_and_version_conflict():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(hours=2)
    event, _replay = _save(actor, baby, start, start + timedelta(minutes=20), 'bad')
    with pytest.raises(ValidationError, match='End is before the start'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=start - timedelta(minutes=1),
            notes='nap',
            idempotency_key='bad-end',
            expected_version=event.version,
            event_id=event.pk,
            now=timezone.now(),
        )
    with pytest.raises(VersionConflict):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=start + timedelta(minutes=25),
            notes='nap',
            idempotency_key='stale',
            expected_version=event.version + 4,
            event_id=event.pk,
            now=timezone.now(),
        )


def test_clearing_an_end_is_blocked_while_another_sleep_is_open():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(hours=5)
    finished, _replay = _save(
        actor, baby, start, start + timedelta(minutes=30), 'finished'
    )
    start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=timezone.now() - timedelta(minutes=10),
        idempotency_key='other-open',
        now=timezone.now(),
    )
    with pytest.raises(ValidationError, match='already has an open sleep'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=None,
            notes='nap',
            idempotency_key='clear-blocked',
            expected_version=finished.version,
            event_id=finished.pk,
            now=timezone.now(),
        )
    finished.refresh_from_db()
    assert finished.sleep_active is False


def test_edit_page_shows_and_saves_an_end_time(client):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_sleep_edit'
    )
    login(client, parent)
    start = timezone.now() - timedelta(hours=4)
    event, _replay = _save(
        admin, baby, start, start + timedelta(minutes=15), 'page-sleep'
    )
    page = client.get(f'/events/{event.pk}/edit/')
    body = page.content.decode()
    assert 'name="ended_at"' in body
    assert 'End time' in body
    saved = client.post(
        f'/events/{event.pk}/edit/',
        {
            'version': event.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': (start + timedelta(minutes=25)).strftime('%Y-%m-%dT%H:%M'),
            'notes': 'longer',
            'idempotency_key': 'page-save',
        },
    )
    assert saved.status_code == 302
    event.refresh_from_db()
    assert event.notes == 'longer'
    assert event.archive['duration_seconds'] == 25 * 60
    assert Event.objects.filter(pk=event.pk, sleep_active=False).exists()
