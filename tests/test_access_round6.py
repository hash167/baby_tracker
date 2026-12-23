"""Round-6 account review regressions. Synthetic values only."""

from __future__ import annotations

import importlib

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, RequestFactory, override_settings

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory
from tests.helpers import add_member, login, make_household, open_invite
from tracker.access import (
    client_ip,
    create_invitation,
    update_membership,
    username_for_email,
)
from tracker.extra_models import Role, TrackedSession

pytestmark = pytest.mark.django_db


def test_client_ip_trusts_forwarded_header_only_from_a_proxy():
    factory = RequestFactory()
    direct = factory.post('/login/', REMOTE_ADDR='203.0.113.9')
    direct.META['HTTP_X_FORWARDED_FOR'] = '198.51.100.7'
    assert client_ip(direct) == '203.0.113.9'

    with override_settings(TRUSTED_PROXY_IPS=('10.0.0.2',)):
        proxied = factory.post('/login/', REMOTE_ADDR='10.0.0.2')
        proxied.META['HTTP_X_FORWARDED_FOR'] = '198.51.100.7, 10.0.0.2'
        assert client_ip(proxied) == '198.51.100.7'


def test_username_containing_at_signs_in_before_email_lookup():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household,
        Role.PARENT,
        actor=actor,
        username='synth@name',
    )
    user.email = 'other-address@example.com'
    user.save(update_fields=['email'])
    client = Client()
    response = client.post(
        '/login/',
        {
            'username': 'synth@name',
            'password': SYNTHETIC_PASSWORD,
            'next': '/',
        },
    )
    assert response.status_code == 302
    assert client.get('/sessions/').status_code == 200
    assert user.username == 'synth@name'


def test_invite_username_strips_disallowed_characters():
    assert username_for_email('bad!name/x@example.com') == 'badnamex'
    assert username_for_email('!!!@example.com') == 'member'


def test_deactivating_the_last_membership_disables_the_django_user():
    household, _baby, actor = make_household()
    admin, _admin_membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_disable_admin'
    )
    parent, membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_disable_parent'
    )
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.PARENT,
        is_active=False,
    )
    parent.refresh_from_db()
    assert parent.is_active is False
    membership.refresh_from_db()
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.PARENT,
        is_active=True,
    )
    parent.refresh_from_db()
    assert parent.is_active is True


def test_password_change_removes_other_tracked_sessions():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_pw_sessions'
    )
    keeper = Client()
    other = Client()
    login(keeper, user)
    login(other, user)
    assert TrackedSession.objects.filter(user=user).count() == 2
    changed = keeper.post(
        '/password/',
        {
            'old_password': SYNTHETIC_PASSWORD,
            'new_password1': 'correct-horse-battery',
            'new_password2': 'correct-horse-battery',
        },
    )
    assert changed.status_code == 302
    assert TrackedSession.objects.filter(user=user).count() == 1
    page = keeper.get('/sessions/')
    assert b'Other device' not in page.content
    assert other.get('/sessions/').status_code == 302


def test_signed_in_user_must_sign_out_before_accepting_an_invite():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_signed_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='needs-signout@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    login(client, admin)
    opened = open_invite(client, token)
    assert b'Sign out before accepting an invitation.' in opened.content
    assert b'Sign out' in opened.content
    refused = client.post(
        '/invite/accept/',
        {
            'token': token,
            'new_password1': 'synthetic-pass-word-1',
            'new_password2': 'synthetic-pass-word-1',
        },
    )
    assert refused.status_code == 200
    assert (
        not get_user_model().objects.filter(email='needs-signout@example.com').exists()
    )
    assert client.get('/portal/').status_code == 200


def test_email_index_migration_names_duplicate_users():
    module = importlib.import_module('tracker.migrations.0014_user_email_ci_unique')
    first = CaregiverFactory(username='synth_dup_a', email='Dup@example.com')
    with connection.cursor() as cursor:
        cursor.execute('DROP INDEX IF EXISTS auth_user_email_ci_uniq')
        cursor.execute(
            'INSERT INTO auth_user '
            '(password, is_superuser, username, first_name, last_name, email, '
            'is_staff, is_active, date_joined) '
            "VALUES ('!', false, 'synth_dup_b', '', '', 'dup@example.com', "
            'false, true, NOW())'
        )
        cursor.execute("SELECT id FROM auth_user WHERE username = 'synth_dup_b'")
        second_id = cursor.fetchone()[0]

    class Editor:
        connection = connection

        def quote_name(self, name):
            return connection.ops.quote_name(name)

        def execute(self, sql):
            raise AssertionError(sql)

    from django.apps import apps

    with pytest.raises(RuntimeError, match='dup@example.com') as caught:
        module.create_email_index(apps, Editor())
    message = str(caught.value)
    assert str(first.pk) in message
    assert str(second_id) in message
