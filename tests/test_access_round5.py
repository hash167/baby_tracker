"""Round-5 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from tests.factories import CaregiverFactory
from tests.helpers import add_member, make_household, open_invite
from tracker.access import create_invitation, user_for_login
from tracker.days import zone_or_utc
from tracker.extra_models import Invitation, Role

pytestmark = pytest.mark.django_db


def test_zone_or_utc_catches_unknown_names_without_pep758_syntax():
    source = open('tracker/days.py', encoding='utf-8').read()
    assert 'except _ZONE_ERRORS:' in source
    assert zone_or_utc('Not/AZone').key == 'UTC'


def test_reinvite_succeeds_after_the_previous_invite_expires():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_reinvite_admin'
    )
    expired, _token = create_invitation(
        actor=admin,
        household=household,
        email='again@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    fresh, token = create_invitation(
        actor=admin,
        household=household,
        email='again@example.com',
        role=Role.PARENT,
    )
    expired.refresh_from_db()
    assert expired.revoked_at is not None
    assert fresh.accepted_at is None
    assert fresh.revoked_at is None
    assert token
    assert Invitation.objects.filter(email='again@example.com').count() == 2


def test_username_login_is_case_sensitive_and_email_login_is_not():
    CaregiverFactory(username='AdminCase', email='upper-admin@example.com')
    CaregiverFactory(username='admincase', email='lower-admin@example.com')
    assert user_for_login('AdminCase').username == 'AdminCase'
    assert user_for_login('admincase').username == 'admincase'
    assert user_for_login('ADMINCASE') is None
    assert user_for_login('LOWER-ADMIN@example.com').username == 'admincase'
    assert user_for_login('UPPER-ADMIN@example.com').username == 'AdminCase'


def test_password_mismatch_keeps_the_password_form():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_invite_retry'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='retry-invite@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    open_invite(client, token)
    failed = client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'different-pass-word',
        },
    )
    assert failed.status_code == 200
    assert b'did not match' in failed.content
    assert b'name="new_password1"' in failed.content
    assert b'id="invite-token"' not in failed.content
    assert token.encode() in failed.content
    assert (
        not get_user_model().objects.filter(email='retry-invite@example.com').exists()
    )


def test_unknown_login_still_runs_the_password_hasher(client, monkeypatch):
    hashed = []
    original = get_user_model().set_password

    def capture(self, raw_password):
        hashed.append(raw_password)
        return original(self, raw_password)

    monkeypatch.setattr(get_user_model(), 'set_password', capture)
    response = client.post(
        '/login/',
        {'username': 'no-such-account', 'password': 'wrong-synthetic'},  # nosec B105
    )
    assert response.status_code == 400
    assert hashed == ['wrong-synthetic']
