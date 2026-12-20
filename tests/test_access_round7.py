"""Round-7 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.utils import timezone

from tests.helpers import add_member, login, make_household, open_invite
from tracker.access import (
    _pair_digest,
    close_expired_invitations,
    create_invitation,
    prune_login_throttles,
    record_login_failure,
)
from tracker.extra_models import Invitation, LoginThrottle, Role, TrackedSession

pytestmark = pytest.mark.django_db


def _signed_admin():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round7_admin'
    )
    client = Client()
    login(client, admin)
    return household, admin, client


def test_portal_keeps_each_open_invite_link_until_dismissed():
    _household, _admin, client = _signed_admin()
    client.post(
        '/portal/',
        {'form': 'invite', 'email': 'first-link@example.com', 'role': 'caregiver'},
    )
    client.post(
        '/portal/',
        {'form': 'invite', 'email': 'second-link@example.com', 'role': 'parent'},
    )
    page = client.get('/portal/')
    assert page.content.count(b'/invite/accept/#') == 4
    first_id = next(iter(client.session['pending_invite_links']))
    client.post(
        '/portal/',
        {'form': 'dismiss-invite', 'invitation_id': first_id},
    )
    remaining = client.get('/portal/')
    assert remaining.content.count(b'/invite/accept/#') == 2
    client.post('/portal/', {'form': 'dismiss-invite'})
    cleared = client.get('/portal/')
    assert b'/invite/accept/#' not in cleared.content


def test_portal_hides_an_invite_link_after_it_is_accepted():
    household, admin, client = _signed_admin()
    invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='accepted-link@example.com',
        role=Role.CAREGIVER,
    )
    session = client.session
    session['pending_invite_links'] = {
        str(invitation.pk): 'http://testserver/invite/accept/#token'
    }
    session.save()
    guest = Client()
    open_invite(guest, token)
    accepted = guest.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert accepted.status_code == 302
    page = client.get('/portal/')
    assert b'/invite/accept/#' not in page.content
    assert str(invitation.pk) not in (client.session.get('pending_invite_links') or {})


def test_close_expired_invitations_runs_when_the_portal_lists_invites():
    household, admin, client = _signed_admin()
    invitation, _token = create_invitation(
        actor=admin,
        household=household,
        email='portal-expired@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    page = client.get('/portal/')
    invitation.refresh_from_db()
    assert invitation.revoked_at is None
    assert b'portal-expired@example.com' not in page.content
    fresh, _fresh_token = create_invitation(
        actor=admin,
        household=household,
        email='portal-expired@example.com',
        role=Role.PARENT,
    )
    assert fresh.revoked_at is None
    assert close_expired_invitations(actor=admin, household=household) == 0
    assert Invitation.objects.filter(
        pk=invitation.pk, revoked_at__isnull=False
    ).exists()


def test_session_list_drops_expired_tracked_sessions():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_stale_session'
    )
    client = Client()
    login(client, user)
    TrackedSession.objects.create(session_key='missing-session-key', user=user)
    live = Session.objects.create(
        session_key='expired-session-key',
        session_data='e30:',
        expire_date=timezone.now() - timedelta(minutes=1),
    )
    TrackedSession.objects.create(session_key=live.session_key, user=user)
    page = client.get('/sessions/')
    assert page.status_code == 200
    keys = set(
        TrackedSession.objects.filter(user=user).values_list('session_key', flat=True)
    )
    assert client.session.session_key in keys
    assert 'missing-session-key' not in keys
    assert 'expired-session-key' not in keys


def test_prune_login_throttles_removes_elapsed_rows():
    now = timezone.now()
    record_login_failure('stale-user', '203.0.113.90', now=now - timedelta(hours=2))
    digest = _pair_digest('stale-user', '203.0.113.90')
    assert LoginThrottle.objects.filter(subject_hash=digest).exists()
    prune_login_throttles(now=now)
    assert not LoginThrottle.objects.filter(subject_hash=digest).exists()
    record_login_failure('fresh-user', '203.0.113.90', now=now)
    assert LoginThrottle.objects.filter(
        subject_hash=_pair_digest('fresh-user', '203.0.113.90')
    ).exists()


def test_trusted_proxy_setting_is_documented():
    readme = open('README.md', encoding='utf-8').read()
    example = open('.env.example', encoding='utf-8').read()
    settings = open('config/settings/base.py', encoding='utf-8').read()
    assert 'TRUSTED_PROXY_IPS' in readme
    assert 'TRUSTED_PROXY_IPS' in example
    assert 'X-Forwarded-For' in settings
