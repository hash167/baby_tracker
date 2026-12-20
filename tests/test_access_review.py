"""Regressions for the accounts review findings. Synthetic values only."""

from __future__ import annotations

import threading
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connections
from django.test import Client, override_settings
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory, EventFactory
from tests.helpers import add_member, login, make_household, open_invite
from tracker.access import (
    _bump,
    _pair_digest,
    create_invitation,
    lockout_status,
    record_login_failure,
    update_membership,
)
from tracker.extra_models import LoginThrottle, Membership, Role, TrackedSession
from tracker.models import Household
from tracker.policy import can_delete_event, can_edit_event

pytestmark = pytest.mark.django_db


def test_stale_auth_session_is_rejected_without_server_error(client):
    session = client.session
    session['_auth_user_id'] = '999999'
    session['_auth_user_backend'] = 'django.contrib.auth.backends.ModelBackend'
    session['_auth_user_hash'] = 'stale-session-hash'
    session.save()
    response = client.get('/sessions/')
    assert response.status_code == 302
    assert response['Location'] == '/login/'


def test_staff_admin_session_survives_the_home_page():
    staff = CaregiverFactory(username='synth_staff', is_staff=True)
    client = Client()
    client.force_login(staff)
    home = client.get('/')
    assert home.status_code == 200
    admin = client.get('/admin/')
    assert admin.status_code == 200
    assert b'Log out' in admin.content or b'logout' in admin.content.lower()


def test_invite_shows_username_and_email_login_works(client):
    household, _baby, admin = make_household()
    add_member(household, Role.ADMIN, actor=admin, username='synth_admin_name')
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='named-caregiver@example.com',
        role=Role.CAREGIVER,
    )
    page = open_invite(client, token)
    assert page.status_code == 200
    assert b'named-caregiver' in page.content
    assert b'named-caregiver@example.com' in page.content
    accepted = client.post(
        '/invite/accept/',
        {
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert accepted.status_code == 302
    home = client.get('/')
    assert b'named-caregiver' in home.content
    account = client.get('/sessions/')
    assert b'named-caregiver' in account.content

    other = Client()
    by_email = other.post(
        '/login/',
        {
            'username': 'named-caregiver@example.com',
            'password': 'synthetic-pass-word-1',  # nosec B105
            'next': '/',
        },
    )
    assert by_email.status_code == 302
    assert other.get('/sessions/').status_code == 200


def test_invite_password_cannot_match_the_email(client):
    household, _baby, admin = make_household()
    add_member(household, Role.ADMIN, actor=admin, username='synth_admin_similar')
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='similar-caregiver@example.com',
        role=Role.CAREGIVER,
    )
    open_invite(client, token)
    response = client.post(
        '/invite/accept/',
        {
            'new_password1': 'similar-caregiver@example.com',
            'new_password2': 'similar-caregiver@example.com',
        },
    )
    assert response.status_code == 200
    assert b'too similar' in response.content.lower()
    assert (
        not get_user_model()
        .objects.filter(email='similar-caregiver@example.com')
        .exists()
    )


def test_login_lockout_on_one_ip_does_not_block_another_ip():
    household, _baby, admin = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_ip_lock'
    )
    attacker = Client(REMOTE_ADDR='203.0.113.10')
    for _attempt in range(5):
        failed = attacker.post(
            '/login/',
            {'username': user.username, 'password': 'wrong-synthetic'},  # nosec B105
        )
        assert failed.status_code == 400
    locked = attacker.post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert locked.status_code == 429

    owner = Client(REMOTE_ADDR='203.0.113.20')
    allowed = owner.post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert allowed.status_code == 302
    assert owner.get('/sessions/').status_code == 200


@override_settings(LOGIN_IP_MAX_FAILURES=3, LOGIN_MAX_FAILURES=50)
def test_one_ip_is_limited_across_usernames():
    client = Client(REMOTE_ADDR='203.0.113.30')
    for index in range(3):
        response = client.post(
            '/login/',
            {'username': f'missing-{index}', 'password': 'wrong-synthetic'},  # nosec B105
        )
        assert response.status_code == 400
    blocked = client.post(
        '/login/',
        {'username': 'missing-later', 'password': 'wrong-synthetic'},  # nosec B105
    )
    assert blocked.status_code == 429


def test_open_redirect_next_values_are_rejected(client):
    household, _baby, admin = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_next'
    )
    for nxt in (
        '/\\evil.example',
        '/\t/evil.example',
        '//evil.example',
        'https://evil.example/',
    ):
        response = client.post(
            '/login/',
            {
                'username': user.username,
                'password': SYNTHETIC_PASSWORD,
                'next': nxt,
            },
        )
        assert response.status_code == 302
        assert response['Location'] == '/'
        client.post('/logout/')


def test_login_redirect_encodes_the_return_query(client):
    response = client.get('/sessions/?range=7d&kind=feed')
    assert response.status_code == 302
    parsed = urlparse(response['Location'])
    assert parsed.path == '/login/'
    assert parse_qs(parsed.query)['next'] == ['/sessions/?range=7d&kind=feed']


def test_login_binds_the_earliest_membership():
    household_a, _baby_a, admin_a = make_household()
    user, first = add_member(
        household_a, Role.PARENT, actor=admin_a, username='synth_two_homes'
    )
    household_b, _baby_b, admin_b = make_household(baby_name='Other Synth')
    second = Membership(
        household=household_b,
        user=user,
        role=Role.PARENT,
        is_active=True,
    )
    second.save(actor=admin_b)
    assert first.created_at <= second.created_at
    client = Client()
    login(client, user)
    assert client.session['household_id'] == str(household_a.pk)
    home = client.get('/')
    assert household_a.name.encode() in home.content


def test_password_change_does_not_leave_a_phantom_session(client):
    household, _baby, admin = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_password'
    )
    login(client, user)
    assert TrackedSession.objects.filter(user=user).count() == 1
    changed = client.post(
        '/password/',
        {
            'old_password': SYNTHETIC_PASSWORD,
            'new_password1': 'correct-horse-battery',
            'new_password2': 'correct-horse-battery',
        },
    )
    assert changed.status_code == 302
    assert TrackedSession.objects.filter(user=user).count() == 1
    page = client.get('/sessions/')
    assert page.status_code == 200
    assert b'Other device' not in page.content
    assert b'This device' in page.content


def test_parent_cannot_edit_or_delete_another_households_event():
    household_a, _baby_a, admin_a = make_household()
    parent, _membership = add_member(
        household_a, Role.PARENT, actor=admin_a, username='synth_edit_a'
    )
    household_b, baby_b, admin_b = make_household(baby_name='Other Synth')
    event = EventFactory(baby=baby_b, created_by=admin_b)
    membership = Membership.objects.get(user=parent, household=household_a)
    assert can_edit_event(membership, event) is False
    assert can_delete_event(membership, event) is False
    assert Household.objects.filter(pk=household_b.pk).exists()


def test_email_uniqueness_is_case_insensitive():
    CaregiverFactory(username='synth_case_a', email='Case.User@example.com')
    with pytest.raises(IntegrityError):
        CaregiverFactory(username='synth_case_b', email='case.user@example.com')


@pytest.mark.django_db(transaction=True)
def test_concurrent_login_failures_reach_lockout():
    username = 'synth_race_login'
    ip = '203.0.113.40'
    errors = []

    def fail():
        try:
            record_login_failure(username, ip)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=fail) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    row = LoginThrottle.objects.get(subject_hash=_pair_digest(username, ip))
    assert row.failures == 8
    assert row.locked_until is not None
    assert row.locked_until > timezone.now()


@pytest.mark.django_db(transaction=True)
def test_concurrent_admin_demotions_keep_one_admin():
    household, _baby, creator = make_household()
    admin_a, membership_a = add_member(
        household, Role.ADMIN, actor=creator, username='synth_admin_race_a'
    )
    admin_b, membership_b = add_member(
        household, Role.ADMIN, actor=creator, username='synth_admin_race_b'
    )
    outcomes = []

    def demote(actor, membership):
        try:
            update_membership(
                actor=actor,
                membership=membership,
                role=Role.PARENT,
                is_active=True,
            )
            outcomes.append('updated')
        except Exception as exc:  # noqa: BLE001
            outcomes.append(str(exc))
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=demote, args=(admin_a, membership_a)),
        threading.Thread(target=demote, args=(admin_b, membership_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    remaining = Membership.objects.filter(
        household=household, role=Role.ADMIN, is_active=True
    ).count()
    assert remaining >= 1
    assert 'updated' in outcomes


@pytest.mark.django_db(transaction=True)
def test_concurrent_invites_for_one_email_create_one_account():
    household, _baby, admin = make_household()
    add_member(household, Role.ADMIN, actor=admin, username='synth_admin_race_invite')
    _first, token_a = create_invitation(
        actor=admin,
        household=household,
        email='race-caregiver@example.com',
        role=Role.CAREGIVER,
    )
    from datetime import timedelta

    from django.utils import timezone

    from tracker.extra_models import Invitation

    second = Invitation(
        household=household,
        email='race-caregiver@example.com',
        role=Role.PARENT,
        expires_at=timezone.now() + timedelta(hours=2),
    )
    second.save(actor=admin)
    from django.core import signing

    from tracker.access import INVITE_SALT

    token_b = signing.dumps(str(second.pk), salt=INVITE_SALT)
    results = []

    def accept(token):
        client = Client()
        try:
            client.get(f'/invite/{token}/')
            response = client.post(
                '/invite/accept/',
                {
                    'new_password1': 'synthetic-pass-word-1',
                    'new_password2': 'synthetic-pass-word-1',
                },
            )
            results.append(response.status_code)
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=accept, args=(token_a,)),
        threading.Thread(target=accept, args=(token_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [200, 302]
    assert (
        get_user_model().objects.filter(email='race-caregiver@example.com').count() == 1
    )


def test_expired_throttle_window_resets_the_failure_count():
    username = 'synth_window_reset'
    ip = '203.0.113.50'
    started = timezone.now()
    for _attempt in range(5):
        record_login_failure(username, ip, now=started)
    assert lockout_status(username, ip, now=started) is True
    later = started + timedelta(seconds=901)
    assert lockout_status(username, ip, now=later) is False
    record_login_failure(username, ip, now=later)
    row = LoginThrottle.objects.get(subject_hash=_pair_digest(username, ip))
    assert row.failures == 1
    assert row.locked_until is None
    assert lockout_status(username, ip, now=later) is False


def test_throttle_bump_recreates_a_row_cleared_by_a_successful_login(monkeypatch):
    digest = _pair_digest('synth_cleared', '203.0.113.60')
    LoginThrottle.objects.create(subject_hash=digest, failures=2)
    original = LoginThrottle.objects.select_for_update
    calls = {'count': 0}

    def flaky_select_for_update(*args, **kwargs):
        queryset = original(*args, **kwargs)
        calls['count'] += 1
        if calls['count'] == 1:
            LoginThrottle.objects.filter(subject_hash=digest).delete()
        return queryset

    monkeypatch.setattr(
        LoginThrottle.objects,
        'select_for_update',
        flaky_select_for_update,
    )
    _bump(digest, now=timezone.now(), limit=5)
    row = LoginThrottle.objects.get(subject_hash=digest)
    assert row.failures == 1


def test_deactivated_login_matches_a_bad_password(client):
    household, _baby, admin = make_household()
    user, membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_hidden_deactivated'
    )
    membership.is_active = False
    membership.save(actor=admin, expected_version=membership.version)
    bad = client.post(
        '/login/',
        {'username': user.username, 'password': 'wrong-synthetic'},  # nosec B105
    )
    deactivated = Client().post(
        '/login/',
        {'username': user.username, 'password': SYNTHETIC_PASSWORD},
    )
    assert bad.status_code == deactivated.status_code == 400
    assert b'Those credentials were not accepted.' in bad.content
    assert b'Those credentials were not accepted.' in deactivated.content
    assert b'deactivated' not in deactivated.content.lower()
