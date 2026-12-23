"""Round-9 account review regressions. Synthetic values only."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory
from tests.helpers import add_member, make_household
from tests.test_bootstrap import _set_env
from tracker.access import create_invitation, login_subject, username_for_email
from tracker.extra_models import AccountControl, Membership, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_case_sensitive_usernames_use_separate_throttle_buckets():
    household, _baby, actor = make_household()
    upper = CaregiverFactory(username='AdminCase', email='upper-case@example.com')
    lower = CaregiverFactory(username='admincase', email='lower-case@example.com')
    for member in (upper, lower):
        membership = Membership(
            household=household,
            user=member,
            role=Role.PARENT,
            is_active=True,
        )
        membership.save(actor=actor)
        AccountControl.objects.get_or_create(user=member)
    assert login_subject('AdminCase') == f'user:{upper.pk}'
    assert login_subject('admincase') == f'user:{lower.pk}'
    assert login_subject('AdminCase') != login_subject('admincase')
    client = Client(REMOTE_ADDR='203.0.113.91')
    for _attempt in range(5):
        failed = client.post(
            '/login/',
            {'username': 'AdminCase', 'password': 'wrong-synthetic'},  # nosec B105
        )
        assert failed.status_code == 400
    locked = client.post(
        '/login/',
        {'username': 'AdminCase', 'password': SYNTHETIC_PASSWORD},
    )
    assert locked.status_code == 429
    other = Client(REMOTE_ADDR='203.0.113.91').post(
        '/login/',
        {'username': 'admincase', 'password': SYNTHETIC_PASSWORD},
    )
    assert other.status_code == 302


def test_username_and_email_share_one_throttle_bucket():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_alias'
    )
    assert login_subject(user.username) == login_subject(user.email.upper())
    assert login_subject(user.username) == f'user:{user.pk}'
    assert login_subject('MissingCase') == 'id:MissingCase'
    assert login_subject('missingcase') == 'id:missingcase'
    client = Client(REMOTE_ADDR='203.0.113.92')
    for _attempt in range(5):
        failed = client.post(
            '/login/',
            {'username': user.email, 'password': 'wrong-synthetic'},  # nosec B105
        )
        assert failed.status_code == 400
    locked = client.post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert locked.status_code == 429


def test_invite_email_cannot_match_an_existing_username():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round9_admin'
    )
    CaregiverFactory(username='taken-handle@example.com', email='other@example.com')
    with pytest.raises(ValidationError, match='already exists'):
        create_invitation(
            actor=admin,
            household=household,
            email='Taken-Handle@example.com',
            role=Role.CAREGIVER,
        )


def test_generated_username_skips_an_existing_email():
    CaregiverFactory(username='email-owner', email='freshname')
    chosen = username_for_email('freshname@example.com')
    assert chosen != 'freshname'
    assert not get_user_model().objects.filter(username=chosen).exists()
    assert not get_user_model().objects.filter(email__iexact=chosen).exists()


def test_bootstrap_rejects_an_email_that_matches_another_username(monkeypatch):
    CaregiverFactory(
        username='synth_bootstrap@example.com',
        email='other-bootstrap@example.com',
    )
    _set_env(monkeypatch)
    with pytest.raises(CommandError, match='matches another account username'):
        call_command('bootstrap_household')
    assert not get_user_model().objects.filter(username='synth_bootstrap').exists()
    assert Household.objects.count() == 0
