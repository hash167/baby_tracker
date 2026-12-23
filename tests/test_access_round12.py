"""Round-12 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import quote

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD
from tests.helpers import add_member, login, make_household, open_invite
from tracker.access import (
    accept_invitation,
    create_invitation,
    update_membership,
)
from tracker.extra_models import Invitation, Role

pytestmark = pytest.mark.django_db


def test_encoded_invite_token_is_accepted():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round12_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='encoded-token@example.com',
        role=Role.CAREGIVER,
    )
    encoded = quote(token, safe='')
    assert '%3A' in encoded
    client = Client()
    opened = client.post('/invite/accept/', {'token': encoded})
    assert opened.status_code == 200
    assert b'encoded-token@example.com' in opened.content
    created = client.post(
        '/invite/accept/',
        {
            'token': encoded,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert created.status_code == 302
    assert get_user_model().objects.filter(email='encoded-token@example.com').exists()


def test_password_change_throttles_failed_current_password_checks():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_round12_pw'
    )
    client = Client(REMOTE_ADDR='203.0.113.120')
    login(client, user)
    for _attempt in range(5):
        failed = client.post(
            '/password/',
            {
                'old_password': 'wrong-synthetic',  # nosec B105
                'new_password1': 'correct-horse-battery',
                'new_password2': 'correct-horse-battery',
            },
        )
        assert failed.status_code == 200
    locked = client.post(
        '/password/',
        {
            'old_password': SYNTHETIC_PASSWORD,
            'new_password1': 'correct-horse-battery',
            'new_password2': 'correct-horse-battery',
        },
    )
    assert locked.status_code == 429
    assert b'Too many attempts' in locked.content
    user.refresh_from_db()
    assert user.check_password(SYNTHETIC_PASSWORD)


def test_reissue_replaces_an_open_invite_and_shows_a_new_link():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round12_reissue'
    )
    invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='reissue@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    login(client, admin)
    client.post('/portal/', {'form': 'dismiss-invite'})
    missing = client.get('/portal/')
    assert b'no longer in this session' in missing.content
    reissued = client.post(f'/portal/invites/{invitation.pk}/reissue/')
    assert reissued.status_code == 302
    invitation.refresh_from_db()
    assert invitation.revoked_at is not None
    page = client.get('/portal/')
    assert b'/invite/accept/#' in page.content
    fresh = Invitation.objects.get(
        email='reissue@example.com', revoked_at__isnull=True, accepted_at__isnull=True
    )
    assert fresh.pk != invitation.pk
    guest = Client()
    opened = open_invite(guest, token)
    assert (
        b'revoked' in opened.content.lower() or b'not valid' in opened.content.lower()
    )


def test_creating_an_invite_does_not_close_another_households_unrelated_expiry():
    household_a, _baby_a, actor_a = make_household()
    admin_a, _membership_a = add_member(
        household_a, Role.ADMIN, actor=actor_a, username='synth_round12_close_a'
    )
    household_b, _baby_b, actor_b = make_household()
    admin_b, _membership_b = add_member(
        household_b, Role.ADMIN, actor=actor_b, username='synth_round12_close_b'
    )
    other, _token = create_invitation(
        actor=admin_b,
        household=household_b,
        email='other-house@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    create_invitation(
        actor=admin_a,
        household=household_a,
        email='this-house@example.com',
        role=Role.PARENT,
    )
    other.refresh_from_db()
    assert other.revoked_at is None
    expired_same, _same_token = create_invitation(
        actor=admin_b,
        household=household_b,
        email='reuse-house@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(hours=80),
    )
    create_invitation(
        actor=admin_a,
        household=household_a,
        email='reuse-house@example.com',
        role=Role.PARENT,
    )
    expired_same.refresh_from_db()
    assert expired_same.revoked_at is not None
    from tracker.access import system_actor

    assert expired_same.updated_by_id == system_actor().pk


def test_disabled_admin_user_does_not_count_as_the_last_admin():
    household, _baby, actor = make_household()
    first, first_membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round12_admin_a'
    )
    second, second_membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round12_admin_b'
    )
    first.is_active = False
    first.save(update_fields=['is_active'])
    with pytest.raises(ValidationError, match='at least one active admin'):
        update_membership(
            actor=second,
            membership=second_membership,
            role=Role.PARENT,
            is_active=True,
        )
    second_membership.refresh_from_db()
    assert second_membership.role == Role.ADMIN
    assert first_membership.role == Role.ADMIN


def test_accept_retries_when_the_generated_username_is_taken(monkeypatch):
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round12_race'
    )
    get_user_model().objects.create_user(
        username='sharedlocal',
        email='other-local@example.com',
        password=SYNTHETIC_PASSWORD,
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='sharedlocal@example.com',
        role=Role.CAREGIVER,
    )
    calls = {'count': 0}
    import tracker.access as access

    original = access.username_for_email

    def flaky(email):
        calls['count'] += 1
        if calls['count'] == 1:
            return 'sharedlocal'
        return original(email)

    monkeypatch.setattr(access, 'username_for_email', flaky)
    user, _membership = accept_invitation(
        token=token,
        password='synthetic-pass-word-1',  # nosec B106
    )
    assert user.email == 'sharedlocal@example.com'
    assert user.username != 'sharedlocal'
