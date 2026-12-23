"""Diaper sheet create/edit, detail fields, audit actor, and isolation."""

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.diapers import create_diaper, flags_for, type_from_flags, update_diaper
from tracker.extra_models import Role
from tracker.models import Event

pytestmark = pytest.mark.django_db


def _parent(client, *, username='synth_diaper_sheet_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_flags_and_dirty_detail_edit_audit():
    assert flags_for('both') == {'wet': True, 'dirty': True, 'dry': False}
    assert type_from_flags(wet=True, dirty=True, dry=False) == 'both'
    _household, baby, actor = make_household()
    when = timezone.now() - timedelta(minutes=10)
    dirty, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dirty',
        occurred_at=when,
        notes='sheet note',
        idempotency_key='sheet-dirty',
        texture='mushy',
        color='brown',
        blowout=True,
        rash=True,
    )
    assert dirty.archive['dirty_texture'] == 'mushy'
    assert dirty.archive['rash'] is True
    assert dirty.history().get().actor_id == actor.pk
    dry = update_diaper(
        actor=actor,
        event=dirty,
        diaper_type='dry',
        occurred_at=when,
        notes='now dry',
        expected_version=dirty.version,
        texture='mushy',
        color='brown',
        blowout=False,
        rash=False,
        replace_detail=True,
    )
    assert dry.diaper_type == 'dry'
    assert dry.notes == 'now dry'
    assert dry.history().filter(action='update').get().actor_id == actor.pk


def test_diaper_sheet_routes_create_edit_and_isolation(client):
    _household, baby, parent = _parent(client)
    sheet = client.get('/diapers/sheet/')
    assert sheet.status_code == 200
    body = sheet.content.decode()
    assert 'Diaper' in body and 'Wet' in body and 'Diaper Rash' in body
    when = timezone.now().strftime('%Y-%m-%dT%H:%M')
    saved = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'wet': '0',
            'dirty': '1',
            'dry': '0',
            'texture': 'solid',
            'color': 'yellow',
            'blowout': '1',
            'rash': '1',
            'occurred_at': when,
            'notes': 'http diaper',
            'idempotency_key': 'http-diaper-sheet',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    assert 'Saved Dirty diaper' in saved.content.decode()
    event = Event.objects.get(baby=baby, kind=Event.Kind.DIAPER)
    assert event.diaper_type == 'dirty'
    assert event.archive['dirty_texture'] == 'solid'
    assert event.archive['dirty_color'] == 'yellow'
    assert event.archive['blowout'] is True
    assert event.archive['rash'] is True
    assert event.history().get().actor_id == parent.pk
    edited = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(event.pk),
            'version': event.version,
            'wet': '1',
            'dirty': '1',
            'dry': '0',
            'texture': 'runny',
            'color': 'green',
            'occurred_at': when,
            'notes': 'edited diaper',
            'idempotency_key': 'http-diaper-edit',
        },
        HTTP_HX_REQUEST='true',
    )
    assert edited.status_code == 200
    event.refresh_from_db()
    assert event.diaper_type == 'both'
    assert event.notes == 'edited diaper'
    assert event.archive['dirty_texture'] == 'runny'
    missing = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'wet': '0',
            'dirty': '0',
            'dry': '0',
            'idempotency_key': 'http-diaper-missing',
        },
        HTTP_HX_REQUEST='true',
    )
    assert missing.status_code == 400
    assert b'Choose wet, dirty, both, or dry.' in missing.content
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _membership = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_diaper_sheet_outsider'
    )
    foreign, _replay = create_diaper(
        actor=outsider,
        baby=other_baby,
        diaper_type='wet',
        occurred_at=timezone.now() - timedelta(minutes=3),
        notes='foreign diaper',
        idempotency_key='foreign-diaper',
    )
    login(client, parent)
    assert client.get(f'/diapers/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'wet': '1',
            'dirty': '0',
            'dry': '0',
            'notes': 'stolen',
            'idempotency_key': 'steal-diaper',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 404
    foreign.refresh_from_db()
    assert foreign.notes == 'foreign diaper'
    activity = client.get('/')
    assert b'data-open-diaper' in activity.content
    history = client.get('/history/')
    assert b'data-open-diaper' in history.content
    opened = client.get(f'/diapers/sheet/?event={event.pk}')
    assert opened.status_code == 200
    assert b'edited diaper' in opened.content
    assert b'data-diaper-id="' + str(event.pk).encode() + b'"' in history.content

    no_version = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(event.pk),
            'wet': '1',
            'dirty': '0',
            'dry': '0',
            'occurred_at': when,
            'notes': 'should conflict',
            'idempotency_key': 'http-diaper-no-version',
        },
        HTTP_HX_REQUEST='true',
    )
    assert no_version.status_code == 409
    event.refresh_from_db()
    assert event.notes == 'edited diaper'

    bad_version = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(event.pk),
            'version': 'abc',
            'wet': '1',
            'dirty': '0',
            'dry': '0',
            'occurred_at': when,
            'notes': 'bad ver',
            'idempotency_key': 'http-diaper-bad-version',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad_version.status_code == 400
    assert b'Enter a valid version.' in bad_version.content

    wet_only = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(event.pk),
            'version': str(event.version),
            'wet': '1',
            'dirty': '0',
            'dry': '0',
            'texture': 'watery',
            'color': 'yellow',
            'occurred_at': when,
            'notes': 'wet only',
            'idempotency_key': 'http-diaper-wet-drops-detail',
        },
        HTTP_HX_REQUEST='true',
    )
    assert wet_only.status_code == 200
    event.refresh_from_db()
    archive = event.archive or {}
    assert not archive.get('dirty_texture')
    assert not archive.get('dirty_color')
