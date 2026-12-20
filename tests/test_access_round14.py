"""Round-14 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory
from tests.helpers import add_member, make_household
from tests.test_bootstrap import _set_env
from tracker.access import (
    _ip_digest,
    close_expired_invitations,
    create_invitation,
    system_actor,
)
from tracker.extra_models import Invitation, LoginThrottle, Membership, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_bootstrap_does_not_reactivate_a_deactivated_admin(monkeypatch):
    _set_env(monkeypatch)
    call_command('bootstrap_household')
    user = get_user_model().objects.get(username='synth_bootstrap')
    membership = Membership.objects.get(user=user)
    membership.is_active = False
    membership.save(actor=user, expected_version=membership.version)
    call_command('bootstrap_household')
    membership.refresh_from_db()
    user.refresh_from_db()
    assert membership.is_active is False
    assert user.is_active is True


def test_bootstrap_does_not_reenable_a_disabled_django_user(monkeypatch):
    _set_env(monkeypatch)
    call_command('bootstrap_household')
    user = get_user_model().objects.get(username='synth_bootstrap')
    user.is_active = False
    user.save(update_fields=['is_active'])
    call_command('bootstrap_household')
    user.refresh_from_db()
    membership = Membership.objects.get(user=user)
    assert user.is_active is False
    assert membership.is_active is True


def test_bootstrap_refuses_an_inactive_existing_user(monkeypatch):
    user = CaregiverFactory(
        username='synth_bootstrap',
        email='synth_bootstrap@example.com',
    )
    user.set_password('synthetic-bootstrap-password')
    user.is_active = False
    user.save()
    _set_env(monkeypatch)
    with pytest.raises(CommandError, match='inactive'):
        call_command('bootstrap_household')
    assert Household.objects.count() == 0
    user.refresh_from_db()
    assert user.is_active is False


def test_invite_noscript_fallback_accepts_a_manual_token():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round14_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='noscript@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    for path in ('/invite/', '/invite/accept/'):
        page = client.get(path)
        assert page.status_code == 200
        assert b'<noscript>' in page.content
        assert b'id="invite-token"' in page.content
        assert page['Referrer-Policy'] == 'no-referrer'
        assert page['Cache-Control'] == 'no-store'
    opened = client.post('/invite/accept/', {'token': token})
    assert b'noscript@example.com' in opened.content


def test_system_expiry_records_the_reserved_system_actor():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round14_system'
    )
    invitation, _token = create_invitation(
        actor=admin,
        household=household,
        email='system-expiry@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    closed = close_expired_invitations(actor=None, household=household)
    invitation.refresh_from_db()
    system = system_actor()
    assert closed == 1
    assert invitation.revoked_at is not None
    assert invitation.updated_by_id == system.pk
    assert system.username == 'system'
    assert system.is_active is False
    assert system.email == ''
    assert not system.has_usable_password()
    assert not Membership.objects.filter(user=system).exists()
    client = Client()
    denied = client.post(
        '/login/',
        {'username': 'system', 'password': 'anything'},  # nosec B105
    )
    assert denied.status_code == 400
    assert Invitation.objects.filter(pk=invitation.pk).exists()


def test_ip_throttle_locks_password_spraying_across_usernames():
    ip = '203.0.113.140'
    client = Client(REMOTE_ADDR=ip)
    for index in range(20):
        response = client.post(
            '/login/',
            {
                'username': f'spray-{index}',
                'password': 'wrong-synthetic',  # nosec B105
            },
        )
        assert response.status_code == 400
    locked = client.post(
        '/login/',
        {'username': 'spray-other', 'password': 'wrong-synthetic'},  # nosec B105
    )
    assert locked.status_code == 429
    row = LoginThrottle.objects.get(subject_hash=_ip_digest(ip))
    assert row.locked_until is not None
    assert row.locked_until > timezone.now()


def test_successful_login_does_not_clear_the_ip_bucket():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_round14_ip'
    )
    ip = '203.0.113.141'
    client = Client(REMOTE_ADDR=ip)
    for index in range(3):
        client.post(
            '/login/',
            {
                'username': f'missing-ip-{index}',
                'password': 'wrong-synthetic',  # nosec B105
            },
        )
    signed_in = client.post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert signed_in.status_code == 302
    row = LoginThrottle.objects.get(subject_hash=_ip_digest(ip))
    assert row.failures == 3
