"""Invite-only accounts, throttling, roles, and session revocation."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD, EventFactory
from tests.helpers import add_member, login, make_household, open_invite
from tracker.access import create_invitation, update_membership
from tracker.extra_models import Invitation, Role
from tracker.models import AuditEntry
from tracker.policy import can_edit_event, membership_for

pytestmark = pytest.mark.django_db


def test_signup_urls_are_not_available(client):
    assert client.get('/signup/').status_code == 404
    assert client.get('/accounts/signup/').status_code == 404


def test_invite_is_single_use_and_expiry_is_enforced(client):
    household, _baby, admin = make_household()
    add_member(household, Role.ADMIN, actor=admin, username='synth_admin_invite')
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='new-caregiver@example.com',
        role=Role.CAREGIVER,
    )
    before = get_user_model().objects.count()
    open_invite(client, token)
    mismatch = client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'other',
        },
    )
    assert mismatch.status_code == 200
    assert get_user_model().objects.count() == before

    response = client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert response.status_code == 302
    assert response['Location'] == '/'
    assert get_user_model().objects.filter(email='new-caregiver@example.com').exists()

    again_client = Client()
    open_invite(again_client, token)
    again = again_client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert again.status_code == 200
    assert b'already used' in again.content

    expired, expired_token = create_invitation(
        actor=admin,
        household=household,
        email='late-caregiver@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    assert expired.expires_at < timezone.now()
    late = open_invite(Client(), expired_token)
    assert late.status_code == 200
    assert b'expired' in late.content
    assert Invitation.objects.filter(pk=expired.pk, accepted_at__isnull=True).exists()


def test_repeated_failed_logins_are_throttled(client):
    household, _baby, admin = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_throttle'
    )
    for _attempt in range(5):
        response = client.post(
            '/login/',
            {'username': user.username, 'password': 'wrong-synthetic'},  # nosec B105
        )
        assert response.status_code == 400
    locked = client.post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert locked.status_code == 429


def test_caregiver_cannot_edit_another_members_entry():
    household, baby, admin = make_household()
    parent, parent_membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_parent_a'
    )
    caregiver, caregiver_membership = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_care_a'
    )
    event = EventFactory(baby=baby, created_by=parent)
    audits = event.history().count()
    caregiver_row = membership_for(caregiver, household)
    parent_row = membership_for(parent, household)
    assert caregiver_row.pk == caregiver_membership.pk
    assert can_edit_event(parent_row, event) is True
    assert can_edit_event(caregiver_row, event) is False
    event.refresh_from_db()
    assert event.history().count() == audits
    assert AuditEntry.objects.filter(object_id=str(event.pk)).count() == audits
    assert parent_membership.role == Role.PARENT


def test_cross_household_and_anonymous_access(client):
    household_a, _baby_a, admin_a = make_household()
    user_a, _membership = add_member(
        household_a, Role.PARENT, actor=admin_a, username='synth_house_a'
    )
    household_b, _baby_b, admin_b = make_household(baby_name='Other Synth')
    user_b, membership_b = add_member(
        household_b, Role.ADMIN, actor=admin_b, username='synth_house_b'
    )
    anon = client.get('/sessions/')
    assert anon.status_code == 302
    assert '/login/' in anon['Location']
    htmx = client.get('/sessions/', HTTP_HX_REQUEST='true')
    assert htmx.status_code == 401
    assert client.get('/').status_code == 200

    login(client, user_a)
    assert client.get('/sessions/').status_code == 200
    assert client.get('/portal/').status_code == 403
    hidden = client.post(
        f'/portal/members/{membership_b.pk}/',
        {'action': 'save', 'role': 'caregiver', 'is_active': '1'},
    )
    assert hidden.status_code == 403
    membership_b.refresh_from_db()
    assert membership_b.role == Role.ADMIN
    assert membership_b.user_id == user_b.pk


def test_parent_and_caregiver_cannot_open_admin_portal(client):
    household, _baby, admin = make_household()
    add_member(household, Role.ADMIN, actor=admin, username='synth_only_admin')
    parent, _parent = add_member(
        household, Role.PARENT, actor=admin, username='synth_not_admin'
    )
    caregiver, _care = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_not_admin_2'
    )
    login(client, parent)
    assert client.get('/portal/').status_code == 403
    other = Client()
    login(other, caregiver)
    assert other.get('/portal/').status_code == 403


def test_deactivation_and_role_change_revoke_sessions():
    household, _baby, admin = make_household()
    admin_user, admin_membership = add_member(
        household, Role.ADMIN, actor=admin, username='synth_revoker'
    )
    parent, parent_membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_revoked'
    )
    first = Client()
    second = Client()
    login(first, parent)
    login(second, parent)
    assert first.get('/sessions/').status_code == 200
    update_membership(
        actor=admin_user,
        membership=parent_membership,
        role=Role.CAREGIVER,
        is_active=True,
    )
    assert first.get('/sessions/').status_code == 302
    assert second.get('/sessions/', HTTP_HX_REQUEST='true').status_code == 401
    rebound = Client()
    login(rebound, parent)
    assert rebound.get('/portal/').status_code == 403

    update_membership(
        actor=admin_user,
        membership=parent_membership,
        role=Role.CAREGIVER,
        is_active=False,
    )
    assert rebound.get('/sessions/').status_code == 302
    blocked = Client().post(
        '/login/',
        {'username': parent.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert blocked.status_code == 400
    assert b'Those credentials were not accepted.' in blocked.content
    assert b'deactivated' not in blocked.content.lower()

    with pytest.raises(Exception, match='at least one active admin'):
        update_membership(
            actor=admin_user,
            membership=admin_membership,
            role=Role.PARENT,
            is_active=True,
        )


def test_admin_portal_invites_and_audits(client):
    household, _baby, admin = make_household()
    admin_user, _membership = add_member(
        household, Role.ADMIN, actor=admin, username='synth_portal'
    )
    login(client, admin_user)
    before = AuditEntry.objects.count()
    response = client.post(
        '/portal/',
        {'form': 'invite', 'email': 'doula@example.com', 'role': 'caregiver'},
    )
    assert response.status_code == 302
    assert response['Location'] == '/portal/'
    shown = client.get('/portal/')
    assert b'/invite/accept/#' in shown.content
    refreshed = client.get('/portal/')
    assert b'/invite/accept/#' in refreshed.content
    dismissed = client.post('/portal/', {'form': 'dismiss-invite'})
    assert dismissed.status_code == 302
    cleared = client.get('/portal/')
    assert b'/invite/accept/#' not in cleared.content
    assert AuditEntry.objects.count() > before
    assert not get_user_model().objects.filter(email='doula@example.com').exists()
    page = client.get('/portal/')
    assert b'synth_portal' in page.content
    assert b'synth_house_b' not in page.content
