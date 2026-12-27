"""Household-wide multi-baby access, selection, and active-baby scoping."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.babies import active_baby_for, create_baby, select_active_baby
from tracker.diapers import create_diaper
from tracker.extra_models import ImportBatch, Membership, Role
from tracker.models import BabyProfile, Event
from tracker.nara import stage_text

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'nara' / 'synthetic_basic.csv'

pytestmark = pytest.mark.django_db


def _parent(client, *, username='synth_multi_parent'):
    household, baby, admin = make_household(baby_name='Synth First')
    parent, membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent, membership


def _second_baby(household, actor, name='Synth Second'):
    baby = BabyProfile(household=household, name=name)
    baby.save(actor=actor)
    return baby


def _diaper(actor, baby, notes, key):
    event, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=timezone.now(),
        notes=notes,
        idempotency_key=key,
    )
    return event


def test_existing_single_baby_household_keeps_working(client):
    household, baby, parent, membership = _parent(client)
    home = client.get('/')
    assert home.status_code == 200
    body = home.content.decode()
    assert 'Synth First' in body
    assert 'Switch baby' in body
    assert membership.active_baby_id is None
    assert active_baby_for(membership).pk == baby.pk
    logged = client.post(
        '/diapers/',
        {
            'diaper_type': 'wet',
            'notes': 'single baby diaper',
            'idempotency_key': 'single-baby-diaper',
        },
        HTTP_HX_REQUEST='true',
    )
    assert logged.status_code == 200
    event = Event.objects.get(notes='single baby diaper')
    assert event.baby_id == baby.pk
    assert event.household_id == household.pk


def test_create_and_rename_baby_use_auditable_save(client):
    household, baby, parent, membership = _parent(client, username='synth_multi_create')
    created = client.post('/babies/create/', {'name': '  Synth Added  '})
    assert created.status_code == 302
    added = BabyProfile.objects.get(household=household, name='Synth Added')
    membership.refresh_from_db()
    assert membership.active_baby_id == added.pk
    history = list(added.history())
    assert history[0].actor_id == parent.pk
    renamed = client.post(
        f'/babies/{added.pk}/rename/',
        {'name': 'Synth Renamed', 'version': str(added.version)},
    )
    assert renamed.status_code == 302
    added.refresh_from_db()
    assert added.name == 'Synth Renamed'
    assert added.version == 2
    blank = client.post('/babies/create/', {'name': '   '})
    assert blank.status_code == 400
    assert 'Enter a baby name.' in blank.content.decode()
    page = client.get('/babies/')
    assert page.status_code == 200
    text = page.content.decode()
    assert 'Synth First' in text
    assert 'Synth Renamed' in text
    assert baby.name in text


def test_two_members_keep_independent_active_babies(client):
    household, first, admin = make_household(baby_name='Synth First')
    second = _second_baby(household, admin)
    user_a, membership_a = add_member(
        household, Role.PARENT, actor=admin, username='synth_multi_a'
    )
    user_b, membership_b = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_multi_b'
    )
    client_a = Client()
    client_b = Client()
    login(client_a, user_a)
    login(client_b, user_b)
    switched = client_a.post(
        f'/babies/{second.pk}/select/',
        {'next': '/'},
    )
    assert switched.status_code == 302
    membership_a.refresh_from_db()
    membership_b.refresh_from_db()
    assert membership_a.active_baby_id == second.pk
    assert membership_b.active_baby_id is None
    assert active_baby_for(membership_a).pk == second.pk
    assert active_baby_for(membership_b).pk == first.pk
    home_a = client_a.get('/').content.decode()
    home_b = client_b.get('/').content.decode()
    assert 'Synth Second' in home_a
    assert 'Synth First' in home_b


def test_cross_household_baby_ids_are_rejected(client):
    household, first, parent, membership = _parent(client, username='synth_multi_home')
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    select = client.post(f'/babies/{other_baby.pk}/select/', {'next': '/'})
    rename = client.post(
        f'/babies/{other_baby.pk}/rename/',
        {'name': 'Hijacked', 'version': str(other_baby.version)},
    )
    assert select.status_code == 404
    assert rename.status_code == 404
    other_baby.refresh_from_db()
    membership.refresh_from_db()
    assert other_baby.name == 'Other Synth'
    assert membership.active_baby_id is None
    membership.active_baby = other_baby
    with pytest.raises(ValidationError):
        membership.save(actor=parent, expected_version=membership.version)
    membership.refresh_from_db()
    assert membership.active_baby_id is None
    with pytest.raises(ValidationError):
        select_active_baby(actor=parent, membership=membership, baby=other_baby)
    assert first.household_id == household.pk
    assert other.pk != household.pk
    assert other_admin.pk != parent.pk


def test_deleted_or_unset_selection_falls_back_to_first_baby(client):
    household, first, parent, membership = _parent(
        client, username='synth_multi_fallback'
    )
    second = _second_baby(household, parent)
    select_active_baby(actor=parent, membership=membership, baby=second)
    membership.refresh_from_db()
    assert active_baby_for(membership).pk == second.pk
    second.delete(actor=parent, expected_version=second.version)
    membership.refresh_from_db()
    assert membership.active_baby_id == second.pk
    assert active_baby_for(membership).pk == first.pk
    home = client.get('/')
    assert home.status_code == 200
    assert 'Synth First' in home.content.decode()


def test_activity_history_trends_and_logging_follow_the_active_baby(client):
    household, first, parent, membership = _parent(client, username='synth_multi_scope')
    second = _second_baby(household, parent)
    first_event = _diaper(parent, first, 'first baby note', 'scope-first')
    _diaper(parent, second, 'second baby note', 'scope-second')
    client.post(f'/babies/{second.pk}/select/', {'next': '/'})
    membership.refresh_from_db()
    assert membership.active_baby_id == second.pk

    activity = client.get('/activity/partial/')
    history = client.get('/history/')
    trends = client.get('/trends/')
    summary = client.get('/activity/summary/?range=today')
    timeline = client.get('/timeline/')
    assert activity.status_code == 200
    assert 'second baby note' in activity.content.decode()
    assert 'first baby note' not in activity.content.decode()
    assert history.status_code == 200
    history_body = history.content.decode()
    assert 'Synth Second' in history_body
    assert 'second baby note' in history_body
    assert 'first baby note' not in history_body
    assert trends.status_code == 200
    assert 'Synth Second' in trends.content.decode()
    assert summary.status_code == 200
    assert timeline.status_code == 200
    timeline_body = timeline.content.decode()
    assert 'second baby note' in timeline_body
    assert 'first baby note' not in timeline_body

    logged = client.post(
        '/diapers/',
        {
            'diaper_type': 'dirty',
            'notes': 'logged on second',
            'idempotency_key': 'scope-log-second',
        },
        HTTP_HX_REQUEST='true',
    )
    assert logged.status_code == 200
    event = Event.objects.get(notes='logged on second')
    assert event.baby_id == second.pk

    hidden = client.get(f'/events/{first_event.pk}/history/')
    assert hidden.status_code == 404
    sheet = client.get(f'/diapers/sheet/?event={first_event.pk}')
    assert sheet.status_code == 404

    csv_export = client.get('/export.csv')
    json_export = client.get('/export.json')
    assert csv_export.status_code == 200
    assert json_export.status_code == 200
    csv_body = csv_export.content.decode()
    json_body = json_export.content.decode()
    assert 'Synth Second' in csv_body
    assert 'second baby note' in csv_body
    assert 'logged on second' in csv_body
    assert 'Synth First' not in csv_body
    assert 'first baby note' not in csv_body
    assert 'Synth Second' in json_body
    assert 'first baby note' not in json_body


def test_nara_import_uses_the_active_baby(client):
    household, first, admin = make_household(baby_name='Synth First')
    parent, membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_multi_import'
    )
    second = _second_baby(household, admin)
    login(client, parent)
    select_active_baby(actor=parent, membership=membership, baby=second)
    batch = stage_text(
        actor=parent,
        household=household,
        baby=second,
        text=FIXTURE.read_text(),
        filename='synthetic-second.csv',
    )
    home = client.get('/import/')
    assert home.status_code == 200
    assert 'Synth Second' in home.content.decode()
    preview = client.get(f'/import/{batch.pk}/')
    assert preview.status_code == 200
    client.post(f'/babies/{first.pk}/select/', {'next': '/import/'})
    hidden = client.get(f'/import/{batch.pk}/')
    assert hidden.status_code == 404
    listed = client.get('/import/')
    assert str(batch.pk) not in listed.content.decode()
    other_batch = ImportBatch.objects.get(pk=batch.pk)
    assert other_batch.baby_id == second.pk


def test_create_baby_helper_rejects_blank_name():
    household, _baby, actor = make_household()
    with pytest.raises(ValidationError):
        create_baby(actor=actor, household=household, name='  ')
    membership = Membership(
        household=household,
        user=actor,
        role=Role.ADMIN,
        is_active=True,
    )
    membership.save(actor=actor)
    assert membership.active_baby_id is None
    assert active_baby_for(membership).name == 'Synth Baby'
