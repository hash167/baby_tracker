"""Round-4 account review regressions. Synthetic values only."""

from __future__ import annotations

import threading
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory
from tests.helpers import add_member, login, make_household
from tests.test_bootstrap import _set_env
from tracker.access import create_invitation, record_login_failure
from tracker.days import zone_or_utc
from tracker.extra_models import AccountControl, Invitation, Membership, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_unknown_timezone_falls_back_to_utc():
    assert zone_or_utc('Not/AZone').key == 'UTC'
    assert zone_or_utc('UTC').key == 'UTC'


def test_bootstrap_rejects_a_mismatched_existing_admin(monkeypatch):
    CaregiverFactory(username='synth_bootstrap', email='other@example.com')
    _set_env(monkeypatch)
    with pytest.raises(CommandError, match='does not match'):
        call_command('bootstrap_household', stdout=StringIO())
    assert Household.objects.count() == 0


def test_username_case_variants_do_not_share_one_lockout():
    household, _baby, actor = make_household()
    user = CaregiverFactory(username='SynthCase', email='synth-case@example.com')
    other = CaregiverFactory(username='synthcase', email='synth-case-lower@example.com')
    for member in (user, other):
        membership = Membership(
            household=household,
            user=member,
            role=Role.PARENT,
            is_active=True,
        )
        membership.save(actor=actor)
        AccountControl.objects.get_or_create(user=member)
    client = Client(REMOTE_ADDR='203.0.113.80')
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
    other_case = Client(REMOTE_ADDR='203.0.113.80').post(
        '/login/',
        {'username': other.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert other_case.status_code == 302


def test_successful_login_does_not_use_an_ip_wide_throttle():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_ip_clear'
    )
    ip = '203.0.113.81'
    for _attempt in range(2):
        record_login_failure('missing-user', ip)
    client = Client(REMOTE_ADDR=ip)
    signed_in = login(client, user)
    assert signed_in.status_code == 302
    again = Client(REMOTE_ADDR=ip).post(
        '/login/',
        {'username': 'missing-user', 'password': 'wrong-synthetic'},  # nosec B105
    )
    assert again.status_code == 400


def test_open_invitation_email_is_unique_per_household():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_invite_unique'
    )
    create_invitation(
        actor=admin,
        household=household,
        email='unique-open@example.com',
        role=Role.CAREGIVER,
    )
    duplicate = Invitation(
        household=household,
        email='Unique-Open@example.com',
        role=Role.PARENT,
        expires_at=timezone.now() + timedelta(hours=2),
    )
    # Invitation.save() translates invite_open_email_ci into ValidationError.
    with pytest.raises(ValidationError, match='already open'):
        duplicate.save(actor=admin)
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
                    ['unique-open@example.com', 'parent', str(household.pk)],
                )


@pytest.mark.django_db(transaction=True)
def test_concurrent_open_invites_create_one_row():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_invite_race'
    )
    outcomes = []

    def invite():
        try:
            create_invitation(
                actor=admin,
                household=household,
                email='race-open@example.com',
                role=Role.CAREGIVER,
            )
            outcomes.append('created')
        except Exception:
            outcomes.append('rejected')
        finally:
            connections.close_all()

    threads = [threading.Thread(target=invite) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count('created') == 1
    assert Invitation.objects.filter(email='race-open@example.com').count() == 1


def test_invite_token_is_not_a_url_path():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_fragment_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='fragment@example.com',
        role=Role.CAREGIVER,
    )
    guest = Client()
    missing = guest.get(f'/invite/{token}/')
    assert missing.status_code == 404
    page = guest.get('/invite/accept/')
    assert b'invite-token' in page.content
    assert b'invite.js' in page.content
    script = (
        Path(__file__).resolve().parents[1] / 'static' / 'js' / 'invite.js'
    ).read_text()
    assert 'location.hash' in script
    assert 'replaceState' not in script
    assert b'replaceState' not in page.content
    opened = guest.post('/invite/accept/', {'token': token})
    assert b'fragment@example.com' in opened.content
    assert token.encode() not in opened.request['PATH_INFO'].encode()


def test_portal_invite_uses_post_redirect_get():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_prg_admin'
    )
    client = Client()
    login(client, admin)
    created = client.post(
        '/portal/',
        {'form': 'invite', 'email': 'prg@example.com', 'role': 'caregiver'},
    )
    assert created.status_code == 302
    assert created['Location'] == '/portal/'
    shown = client.get('/portal/')
    assert b'/invite/accept/#' in shown.content
    again = client.get('/portal/')
    assert b'/invite/accept/#' in again.content


def test_email_unique_migration_uses_the_user_table_name():
    from django.contrib.auth import get_user_model

    table = get_user_model()._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT indexdef FROM pg_indexes WHERE indexname = %s',
            ['auth_user_email_ci_uniq'],
        )
        row = cursor.fetchone()
    assert row is not None
    assert table in row[0]
