"""Round-11 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from tests.helpers import add_member, make_household, open_invite
from tests.test_bootstrap import _set_env
from tracker.access import create_invitation
from tracker.extra_models import Invitation, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_accept_page_shows_email_and_username_only_after_creation():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round11_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='shown-later@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    opened = open_invite(client, token)
    assert b'shown-later@example.com' in opened.content
    assert b'invite-username' not in opened.content
    assert b'Your username will be' not in opened.content
    created = client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
        follow=True,
    )
    user = get_user_model().objects.get(email='shown-later@example.com')
    assert created.status_code == 200
    assert user.username.encode() in created.content
    assert b'Your username is' in created.content


def test_open_invite_email_is_unique_across_households():
    household_a, _baby_a, actor_a = make_household()
    admin_a, _membership_a = add_member(
        household_a, Role.ADMIN, actor=actor_a, username='synth_round11_a'
    )
    household_b, _baby_b, actor_b = make_household()
    admin_b, _membership_b = add_member(
        household_b, Role.ADMIN, actor=actor_b, username='synth_round11_b'
    )
    create_invitation(
        actor=admin_a,
        household=household_a,
        email='shared-open@example.com',
        role=Role.CAREGIVER,
    )
    with pytest.raises(ValidationError, match='already open'):
        create_invitation(
            actor=admin_b,
            household=household_b,
            email='Shared-Open@example.com',
            role=Role.PARENT,
        )
    duplicate = Invitation(
        household=household_b,
        email='shared-open@example.com',
        role=Role.PARENT,
        expires_at=timezone.now() + timedelta(hours=2),
    )
    # Invitation.save() translates the global open-email index into ValidationError.
    with pytest.raises(ValidationError, match='already open'):
        duplicate.save(actor=admin_b)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tracker_invitation (
                        id, version, created_at, updated_at, email, role,
                        expires_at, household_id
                    )
                    VALUES (
                        gen_random_uuid(), 1, NOW(), NOW(), %s, %s,
                        NOW() + interval '2 hours', %s
                    )
                    """,
                    ['shared-open@example.com', 'parent', str(household_b.pk)],
                )


def test_bootstrap_rejects_invalid_username_and_email(monkeypatch):
    _set_env(monkeypatch, BOOTSTRAP_ADMIN_USERNAME='bad name')
    with pytest.raises(CommandError):
        call_command('bootstrap_household')
    assert not get_user_model().objects.filter(username='bad name').exists()
    _set_env(monkeypatch, BOOTSTRAP_ADMIN_EMAIL='not-an-email')
    with pytest.raises(CommandError, match='valid BOOTSTRAP_ADMIN_EMAIL'):
        call_command('bootstrap_household')
    assert Household.objects.count() == 0


def test_recovery_and_throttle_docs_match_the_implementation():
    decision = open(
        'docs/decisions/0001-invitation-delivery.md', encoding='utf-8'
    ).read()
    readme = open('README.md', encoding='utf-8').read()
    assert 'changepassword' in decision
    assert 'deferred' in decision
    assert 'user:{pk}' in readme
    assert 'unresolved identifier' in readme
