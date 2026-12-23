"""Sleep start/stop/save, one open sleep, and household isolation."""

from datetime import datetime, timedelta, timezone

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.models import Event
from tracker.sleeps import open_sleep, save_sleep, start_sleep, stop_sleep

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _parent(client, *, username='synth_sleep_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_start_stop_save_and_one_open_sleep():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, replay = start_sleep(
        actor=actor, baby=baby, occurred_at=start, idempotency_key='s1', now=start
    )
    assert replay is False and event.sleep_active is True
    later = start + timedelta(minutes=5)
    again, _replay = start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=later,
        idempotency_key='s2',
        now=later,
    )
    assert again.pk == event.pk
    assert Event.objects.filter(baby=baby, sleep_active=True).count() == 1
    stopped, _replay = stop_sleep(
        actor=actor,
        baby=baby,
        idempotency_key='stop-1',
        expected_version=event.version,
        now=start + timedelta(minutes=12),
    )
    assert stopped.sleep_active is False
    assert stopped.archive['duration_seconds'] == 12 * 60
    assert open_sleep(baby) is None
    saved, _replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=start + timedelta(minutes=20),
        notes='quiet nap',
        idempotency_key='save-1',
        expected_version=stopped.version,
        event_id=stopped.pk,
        now=start + timedelta(minutes=20),
    )
    assert saved.notes == 'quiet nap' and saved.archive['duration_seconds'] == 1200
    assert saved.history().filter(action='update').exists()
    duplicate = Event(
        baby=baby,
        kind=Event.Kind.SLEEP,
        occurred_at=start,
        recorded_at=start,
        sleep_active=True,
        archive={'duration_seconds': '', 'ended_at': ''},
    )
    start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start + timedelta(hours=2),
        idempotency_key='s3',
        now=start + timedelta(hours=2),
    )
    with pytest.raises(ValidationError):
        duplicate.save(actor=actor)
    with pytest.raises(ValidationError, match='already has an open sleep'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=None,
            notes='',
            idempotency_key='clear-blocked',
            expected_version=saved.version,
            event_id=saved.pk,
            now=start + timedelta(hours=2),
        )


def test_sleep_sheet_routes_and_cross_household_isolation(client):
    _household, baby, parent = _parent(client)
    sheet = client.get('/sleeps/sheet/')
    assert sheet.status_code == 200 and 'Start Timer' in sheet.content.decode()
    start = dj_timezone.now() - timedelta(hours=1)
    started = client.post(
        '/sleeps/',
        {
            'action': 'start',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'http-start',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started.status_code == 200 and b'Stop Timer' in started.content
    event = open_sleep(baby)
    assert event.history().get().actor_id == parent.pk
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
    event.refresh_from_db()
    saved = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': (start + timedelta(minutes=25)).strftime('%Y-%m-%dT%H:%M'),
            'notes': 'http nap',
            'idempotency_key': 'http-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200 and 'Saved Sleep' in saved.content.decode()
    event.refresh_from_db()
    assert event.notes == 'http nap' and event.sleep_active is False
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_sleep_outsider'
    )
    foreign, _replay = start_sleep(
        actor=outsider,
        baby=other_baby,
        occurred_at=start,
        idempotency_key='foreign-sleep',
        now=start,
    )
    login(client, parent)
    assert client.get(f'/sleeps/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': (start + timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'steal-sleep',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 400
    foreign.refresh_from_db()
    assert foreign.sleep_active is True
    assert client.get('/sleeps/sheet/').status_code == 200
