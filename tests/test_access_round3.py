"""Round-3 account review regressions. Synthetic values only."""

from __future__ import annotations

import threading
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import Client

from tests.factories import CaregiverFactory
from tests.helpers import add_member, login, make_household, open_invite
from tests.test_bootstrap import ENV, _set_env
from tracker.access import create_invitation
from tracker.extra_models import Invitation, Role, TrackedSession
from tracker.models import Household

pytestmark = pytest.mark.django_db


def _admin_client():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round3_admin'
    )
    client = Client()
    login(client, admin)
    return household, admin, client


def test_invalid_timezone_is_rejected_and_household_pages_stay_up():
    household, admin, client = _admin_client()
    response = client.post(
        '/portal/',
        {'form': 'timezone', 'timezone': 'Not/AZone'},
    )
    assert response.status_code == 200
    assert b'IANA' in response.content
    household.refresh_from_db()
    assert household.timezone == 'UTC'
    assert client.get('/').status_code == 200
    assert client.get('/portal/').status_code == 200


def test_stored_invalid_timezone_falls_back_instead_of_failing():
    household, admin, client = _admin_client()
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            'UPDATE tracker_household SET timezone = %s WHERE id = %s',
            ['Not/AZone', str(household.pk)],
        )
    home = client.get('/')
    assert home.status_code == 200
    assert client.get('/sessions/').status_code == 200


def test_bootstrap_rejects_an_invalid_timezone(monkeypatch):
    _set_env(monkeypatch, BOOTSTRAP_TIMEZONE='Not/AZone')
    with pytest.raises(CommandError, match='IANA'):
        call_command('bootstrap_household')
    assert Household.objects.count() == 0


def test_invite_role_defaults_to_caregiver():
    _household, _admin, client = _admin_client()
    page = client.get('/portal/')
    assert page.status_code == 200
    invite_select = (
        page.content.decode().split('id="invite-role"', 1)[1].split('</select>', 1)[0]
    )
    assert 'value="caregiver" selected' in invite_select
    assert 'value="admin" selected' not in invite_select


def test_admin_can_revoke_an_open_invitation():
    household, admin, client = _admin_client()
    invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='revoke-me@example.com',
        role=Role.CAREGIVER,
    )
    page = client.get('/portal/')
    assert b'revoke-me@example.com' in page.content
    revoked = client.post(f'/portal/invites/{invitation.pk}/revoke/')
    assert revoked.status_code == 302
    invitation.refresh_from_db()
    assert invitation.revoked_at is not None
    guest = Client()
    accept = open_invite(guest, token)
    assert b'revoked' in accept.content
    blocked = guest.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert blocked.status_code == 200
    assert not get_user_model().objects.filter(email='revoke-me@example.com').exists()


def test_invitation_rejects_bad_existing_and_duplicate_emails():
    household, admin, _client = _admin_client()
    with pytest.raises(ValidationError, match='valid email'):
        create_invitation(
            actor=admin,
            household=household,
            email='not-an-email',
            role=Role.CAREGIVER,
        )
    with pytest.raises(ValidationError, match='already exists'):
        create_invitation(
            actor=admin,
            household=household,
            email=admin.email,
            role=Role.CAREGIVER,
        )
    create_invitation(
        actor=admin,
        household=household,
        email='open-invite@example.com',
        role=Role.CAREGIVER,
    )
    with pytest.raises(ValidationError, match='already open'):
        create_invitation(
            actor=admin,
            household=household,
            email='Open-Invite@example.com',
            role=Role.PARENT,
        )
    assert Invitation.objects.filter(email='not-an-email').count() == 0


@pytest.mark.django_db(transaction=True)
def test_concurrent_bad_logins_cannot_exceed_the_failure_limit():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_burst'
    )
    statuses = []

    def fail():
        client = Client(REMOTE_ADDR='203.0.113.70')
        try:
            response = client.post(
                '/login/',
                {'username': user.username, 'password': 'wrong-synthetic'},  # nosec B105
            )
            statuses.append(response.status_code)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=fail) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert statuses.count(400) == 5
    assert statuses.count(429) == 3


def test_revoke_other_sessions_invalidates_an_untracked_session():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_untracked'
    )
    keeper = Client()
    other = Client()
    login(keeper, user)
    login(other, user)
    TrackedSession.objects.filter(user=user).exclude(
        session_key=keeper.session.session_key
    ).delete()
    revoked = keeper.post('/sessions/others/')
    assert revoked.status_code == 302
    assert keeper.get('/sessions/').status_code == 200
    assert other.get('/sessions/').status_code == 302


def test_bootstrap_email_collision_is_a_command_error(monkeypatch):
    CaregiverFactory(username='someone_else', email=ENV['BOOTSTRAP_ADMIN_EMAIL'])
    _set_env(monkeypatch)
    with pytest.raises(CommandError, match='already used'):
        call_command('bootstrap_household')
    assert Household.objects.count() == 0
    assert not get_user_model().objects.filter(username='synth_bootstrap').exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_bootstrap_creates_one_household(monkeypatch):
    _set_env(monkeypatch)
    errors = []

    def run():
        try:
            call_command('bootstrap_household', stdout=StringIO())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert Household.objects.count() == 1
    assert get_user_model().objects.filter(username='synth_bootstrap').count() == 1


def test_invite_token_is_exchanged_for_a_clean_url():
    household, admin, _client = _admin_client()
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='clean-url@example.com',
        role=Role.CAREGIVER,
    )
    guest = Client()
    page = guest.get('/invite/accept/')
    assert page.status_code == 200
    assert token.encode() not in page.content
    assert page['Referrer-Policy'] == 'no-referrer'
    assert page['Cache-Control'] == 'no-store'
    opened = guest.post('/invite/accept/', {'token': token})
    assert opened.status_code == 200
    assert b'clean-url@example.com' in opened.content
    assert opened['Referrer-Policy'] == 'no-referrer'
    assert opened['Cache-Control'] == 'no-store'


@pytest.fixture
def exported_spans():
    from config.telemetry import memory_exporter

    exporter = memory_exporter()
    exporter.clear()
    yield exporter
    exporter.clear()


def test_invite_span_route_does_not_include_the_token(client, exported_spans):
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_trace_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='trace-invite@example.com',
        role=Role.CAREGIVER,
    )
    client.post('/invite/accept/', {'token': token})
    spans = exported_spans.get_finished_spans()
    blob = ' '.join(
        str(value) for span in spans for value in (span.attributes or {}).values()
    )
    assert token not in blob
    routes = [
        span.attributes.get('http.route')
        for span in spans
        if span.attributes and span.attributes.get('http.route')
    ]
    assert any(route and 'invite' in route for route in routes)
