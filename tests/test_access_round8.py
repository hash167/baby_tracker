"""Round-8 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone

from tests.factories import CaregiverFactory
from tests.helpers import add_member, login, make_household
from tests.test_bootstrap import _set_env
from tracker.access import create_invitation, user_for_login
from tracker.extra_models import Invitation, Membership, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_login_rejects_a_username_that_matches_another_users_email():
    CaregiverFactory(username='shared-id', email='owner@example.com')
    CaregiverFactory(username='other-user', email='shared-id')
    CaregiverFactory(username='same-person', email='same-person')
    assert user_for_login('shared-id') is None
    assert user_for_login('same-person').username == 'same-person'
    assert user_for_login('owner@example.com').username == 'shared-id'


def test_bootstrap_rejects_a_username_that_matches_another_email(monkeypatch):
    CaregiverFactory(username='other-admin', email='synth_bootstrap')
    _set_env(monkeypatch)
    with pytest.raises(CommandError, match='matches another account email'):
        call_command('bootstrap_household')
    assert not get_user_model().objects.filter(username='synth_bootstrap').exists()
    assert Household.objects.count() == 0


def test_bootstrap_reactivates_a_disabled_admin_user(monkeypatch):
    _set_env(monkeypatch)
    call_command('bootstrap_household')
    user = get_user_model().objects.get(username='synth_bootstrap')
    membership = Membership.objects.get(user=user)
    membership.is_active = False
    membership.save(actor=user, expected_version=membership.version)
    user.is_active = False
    user.save(update_fields=['is_active'])
    call_command('bootstrap_household')
    user.refresh_from_db()
    membership.refresh_from_db()
    assert membership.is_active is False
    assert user.is_active is False


def test_invite_page_keeps_the_hash_until_continue():
    page = Client().get('/invite/accept/')
    assert b'invite.js' in page.content
    script = (
        Path(__file__).resolve().parents[1] / 'static' / 'js' / 'invite.js'
    ).read_text()
    assert 'location.hash' in script
    assert 'replaceState' not in script
    assert b'replaceState' not in page.content
    assert b'action="/invite/accept/"' in page.content


def test_portal_get_does_not_close_expired_invitations():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round8_admin'
    )
    invitation, _token = create_invitation(
        actor=admin,
        household=household,
        email='get-expired@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    client = Client()
    login(client, admin)
    page = client.get('/portal/')
    invitation.refresh_from_db()
    assert page.status_code == 200
    assert invitation.revoked_at is None
    assert b'get-expired@example.com' not in page.content
    fresh, _fresh_token = create_invitation(
        actor=admin,
        household=household,
        email='get-expired@example.com',
        role=Role.PARENT,
    )
    invitation.refresh_from_db()
    assert invitation.revoked_at is not None
    assert fresh.revoked_at is None
    assert Invitation.objects.filter(email='get-expired@example.com').count() == 2
