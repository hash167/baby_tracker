"""Active sleep timer, manual naps, and undo."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.exceptions import VersionConflict
from tracker.extra_models import Role
from tracker.models import AuditEntry, Event
from tracker.sleeps import open_sleep, save_sleep, start_sleep, stop_sleep

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _start(actor, baby, when, key='sleep-start'):
    return start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=when,
        idempotency_key=key,
        now=when,
    )


def test_start_persists_and_reopens_the_same_active_sleep():
    _household, baby, actor = make_household()
    when = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, replay = _start(actor, baby, when)
    assert replay is False
    assert event.sleep_active is True
    assert event.archive['ended_at'] == ''
    assert event.history().filter(action=AuditEntry.Action.CREATE).exists()
    again, replay = _start(actor, baby, when + timedelta(minutes=5), key='sleep-again')
    assert again.pk == event.pk
    assert replay is False
    assert open_sleep(baby).pk == event.pk
    assert Event.objects.filter(baby=baby, sleep_active=True).count() == 1


def test_stop_sets_the_end_and_keeps_the_row():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, _replay = _start(actor, baby, start)
    stopped, replay = stop_sleep(
        actor=actor,
        baby=baby,
        idempotency_key='sleep-stop',
        expected_version=event.version,
        now=start + timedelta(minutes=12),
    )
    assert replay is False
    assert stopped.sleep_active is False
    assert stopped.archive['duration_seconds'] == 12 * 60
    assert open_sleep(baby) is None
    assert stopped.history().filter(action=AuditEntry.Action.UPDATE).exists()


def test_manual_start_and_end_is_not_active():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 13, tzinfo=UTC)
    end = start + timedelta(hours=1, minutes=5)
    event, replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=end,
        notes='quiet nap',
        idempotency_key='manual-nap',
        now=end,
    )
    assert replay is False
    assert event.sleep_active is False
    assert event.notes == 'quiet nap'
    assert event.archive['duration_seconds'] == 3900
    assert open_sleep(baby) is None


def test_editing_the_start_of_a_running_sleep_keeps_it_active():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, _replay = _start(actor, baby, start)
    revised, replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start - timedelta(minutes=20),
        ended_at=None,
        notes='',
        idempotency_key='revise-start',
        expected_version=event.version,
        event_id=event.pk,
        now=start,
    )
    assert replay is False
    assert revised.pk == event.pk
    assert revised.sleep_active is True
    assert revised.occurred_at == start - timedelta(minutes=20)
    assert revised.version == event.version + 1


def test_end_before_start_is_rejected():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    with pytest.raises(ValidationError, match='End is before the start'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=start - timedelta(minutes=1),
            notes='',
            idempotency_key='bad-end',
            now=start,
        )
    assert Event.objects.filter(baby=baby).count() == 0


def test_same_key_does_not_apply_twice():
    _household, baby, actor = make_household()
    when = datetime(2026, 11, 27, 15, tzinfo=UTC)
    first, _replay = _start(actor, baby, when, key='same-key')
    second, replay = _start(actor, baby, when + timedelta(hours=2), key='same-key')
    assert replay is True
    assert second.pk == first.pk
    assert second.occurred_at == when
    assert first.history().count() == 1


def test_database_rejects_a_second_active_sleep():
    _household, baby, actor = make_household()
    when = datetime(2026, 11, 27, 15, tzinfo=UTC)
    _start(actor, baby, when)
    duplicate = Event(
        baby=baby,
        kind=Event.Kind.SLEEP,
        occurred_at=when,
        recorded_at=when,
        sleep_active=True,
        archive={'duration_seconds': '', 'ended_at': ''},
    )
    with pytest.raises(ValidationError):
        duplicate.save(actor=actor)


def test_stale_stop_conflicts():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, _replay = _start(actor, baby, start)
    with pytest.raises(VersionConflict):
        stop_sleep(
            actor=actor,
            baby=baby,
            idempotency_key='stale-stop',
            expected_version=event.version + 3,
            now=start + timedelta(minutes=1),
        )
    assert open_sleep(baby).sleep_active is True


def test_sheet_reopens_the_running_timer_and_undo_removes_it(client):
    household, _baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_sleep_parent'
    )
    login(client, parent)
    page = client.get('/sleeps/sheet/')
    assert page.status_code == 200
    body = page.content.decode()
    assert 'Start Timer' in body
    assert 'Today' in body
    assert 'name="minutes"' not in body
    start = dj_timezone.now().astimezone(UTC) - timedelta(hours=2)
    end = start + timedelta(minutes=40)
    started = client.post(
        '/sleeps/',
        {
            'action': 'start',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'http-start',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started.status_code == 200
    assert b'Stop Timer' in started.content
    reopened = client.get('/sleeps/sheet/')
    assert b'Stop Timer' in reopened.content
    assert b'data-running="1"' in reopened.content
    event = open_sleep(Event.objects.get().baby)
    stopped = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'version': event.version,
            'idempotency_key': 'http-stop',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stopped.status_code == 200
    assert b'Start Timer' not in stopped.content
    event.refresh_from_db()
    saved = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': end.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'quiet nap',
            'idempotency_key': 'http-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    text = saved.content.decode()
    assert 'Saved Sleep' in text
    assert 'quiet nap' not in text
    event.refresh_from_db()
    assert event.notes == 'quiet nap'
    assert event.sleep_active is False
    undone = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version},
        HTTP_HX_REQUEST='true',
    )
    assert b'Removed' in undone.content
    event.refresh_from_db()
    assert event.deleted_at is not None
    assert event.history().filter(action=AuditEntry.Action.DELETE).exists()


@pytest.mark.django_db(transaction=True)
def test_two_simultaneous_starts_create_one_sleep():
    _household, baby, actor = make_household()
    barrier = threading.Barrier(2)
    found = []
    errors = []
    when = datetime(2026, 11, 27, 15, tzinfo=UTC)

    def worker(key):
        connection.close()
        try:
            barrier.wait(timeout=5)
            event, _replay = start_sleep(
                actor=actor,
                baby=baby,
                occurred_at=when,
                idempotency_key=key,
                now=when,
            )
            found.append(event.pk)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=worker, args=(f'start-{index}',)) for index in (1, 2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert len(found) == 2
    assert found[0] == found[1]
    assert Event.objects.filter(baby=baby, sleep_active=True).count() == 1
