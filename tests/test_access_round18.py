"""Round-18 account review regressions. Synthetic values only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tests.factories import SYNTHETIC_PASSWORD, CaregiverFactory
from tests.helpers import add_member, login, make_household
from tracker.access import (
    client_ip,
    close_expired_invitations,
    create_invitation,
    lock_login_attempt,
    normalize_ip,
    record_login_failure,
)
from tracker.extra_models import Invitation, Role

pytestmark = pytest.mark.django_db

WRONG_CREDENTIAL = 'synthetic-incorrect-value'


def test_close_expired_invitations_locks_rows_in_pk_order():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round18_order'
    )
    created_at = timezone.now() - timedelta(days=5)
    create_invitation(
        actor=admin,
        household=household,
        email='expired-one@example.com',
        role=Role.CAREGIVER,
        now=created_at,
    )
    create_invitation(
        actor=admin,
        household=household,
        email='expired-two@example.com',
        role=Role.PARENT,
        now=created_at,
    )

    with CaptureQueriesContext(connection) as captured:
        closed = close_expired_invitations(actor=admin, household=household)

    assert closed == 2
    lock_queries = [
        query['sql']
        for query in captured.captured_queries
        if 'FOR UPDATE' in query['sql'] and 'tracker_invitation' in query['sql']
    ]
    assert lock_queries
    assert 'ORDER BY "tracker_invitation"."id" ASC' in lock_queries[0]


def test_ip_canonicalization_merges_ipv6_ports_and_trusted_proxies():
    assert normalize_ip('2001:0DB8:0000:0000:0000:0000:0000:0001') == '2001:db8::1'
    assert normalize_ip('[2001:0DB8::1]:8443') == '2001:db8::1'
    assert normalize_ip('198.51.100.7:54321') == '198.51.100.7'
    assert normalize_ip('::FFFF:10.0.0.2') == '10.0.0.2'

    factory = RequestFactory()
    with override_settings(TRUSTED_PROXY_IPS=('2001:0DB8::1', '::ffff:10.0.0.2')):
        ipv6_req = factory.get(
            '/login/',
            REMOTE_ADDR='2001:db8:0:0:0:0:0:1',
            HTTP_X_FORWARDED_FOR='[2001:0DB8::5]:443, 2001:0db8::1',
        )
        assert client_ip(ipv6_req) == '2001:db8::5'

        ipv4_req = factory.get(
            '/login/',
            REMOTE_ADDR='10.0.0.2',
            HTTP_X_FORWARDED_FOR='198.51.100.7:54321, 10.0.0.2:8080',
        )
        assert client_ip(ipv4_req) == '198.51.100.7'

    with override_settings(LOGIN_MAX_IP_FAILURES=3):
        record_login_failure('id:first', '2001:0DB8::9')
        record_login_failure('id:second', '2001:db8:0:0:0:0:0:9')
        record_login_failure('id:third', '[2001:DB8::9]:51234')
        assert lock_login_attempt('id:fourth', '2001:db8::9') is True


def test_create_invitation_skips_system_actor_when_no_expired_invites():
    existing_system = CaregiverFactory(
        username='system',
        email='existing-system@example.com',
    )
    existing_system.set_password(SYNTHETIC_PASSWORD)
    existing_system.is_active = True
    existing_system.save()

    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round18_sys_ok'
    )
    client = Client()
    login(client, admin)

    response = client.post(
        '/portal/',
        {'form': 'invite', 'email': 'fresh-invite@example.com', 'role': 'caregiver'},
    )
    assert response.status_code == 302
    assert Invitation.objects.filter(
        household=household, email='fresh-invite@example.com'
    ).exists()


def test_create_invitation_handles_unavailable_system_actor_cleanly():
    existing_system = CaregiverFactory(
        username='system',
        email='taken-system@example.com',
    )
    existing_system.set_password(SYNTHETIC_PASSWORD)
    existing_system.is_active = True
    existing_system.save()

    household_a, _baby_a, actor_a = make_household()
    admin_a, _m_a = add_member(
        household_a, Role.ADMIN, actor=actor_a, username='synth_round18_admin_a'
    )
    household_b, _baby_b, actor_b = make_household()
    admin_b, _m_b = add_member(
        household_b, Role.ADMIN, actor=actor_b, username='synth_round18_admin_b'
    )
    create_invitation(
        actor=admin_b,
        household=household_b,
        email='cross-expired@example.com',
        role=Role.CAREGIVER,
        now=timezone.now() - timedelta(days=5),
    )

    with pytest.raises(ValidationError, match='reserved system account'):
        create_invitation(
            actor=admin_a,
            household=household_a,
            email='cross-expired@example.com',
            role=Role.PARENT,
        )

    client = Client()
    login(client, admin_a)
    response = client.post(
        '/portal/',
        {
            'form': 'invite',
            'email': 'cross-expired@example.com',
            'role': 'parent',
        },
    )
    assert response.status_code == 200
    assert b'reserved system account' in response.content


def test_admin_login_throttles_failures_and_shares_product_lockout():
    staff = CaregiverFactory(
        username='synth_round18_staff',
        email='staff18@example.com',
        is_staff=True,
        is_superuser=True,
    )

    client = Client()
    with override_settings(LOGIN_MAX_FAILURES=3, LOGIN_MAX_IP_FAILURES=20):
        get_page = client.get('/admin/login/')
        assert get_page.status_code == 200

        for _ in range(3):
            failed = client.post(
                '/admin/login/',
                {'username': staff.username, 'password': WRONG_CREDENTIAL},
                REMOTE_ADDR='198.51.100.40',
            )
            assert failed.status_code == 200

        blocked = client.post(
            '/admin/login/',
            {'username': staff.username, 'password': SYNTHETIC_PASSWORD},
            REMOTE_ADDR='198.51.100.40',
        )
        assert blocked.status_code == 429
        assert blocked['Cache-Control'] == 'no-store'
        assert b'Too many attempts. Try again later.' in blocked.content
        assert '_auth_user_id' not in client.session

        # Failures on /login/ also lock /admin/login/ for the same account and IP.
        for _ in range(3):
            resp = client.post(
                '/login/',
                {'username': staff.username, 'password': WRONG_CREDENTIAL},
                REMOTE_ADDR='198.51.100.42',
            )
            assert resp.status_code == 400
        cross_blocked = client.post(
            '/admin/login/',
            {'username': staff.username, 'password': SYNTHETIC_PASSWORD},
            REMOTE_ADDR='198.51.100.42',
        )
        assert cross_blocked.status_code == 429
        assert '_auth_user_id' not in client.session

        # A different IP still works and clears its own failure bucket on success.
        client.post(
            '/admin/login/',
            {'username': staff.username, 'password': WRONG_CREDENTIAL},
            REMOTE_ADDR='198.51.100.41',
        )
        ok = client.post(
            '/admin/login/',
            {'username': staff.username, 'password': SYNTHETIC_PASSWORD},
            REMOTE_ADDR='198.51.100.41',
        )
        assert ok.status_code == 302
        assert client.session.get('_auth_user_id') == str(staff.pk)


def test_admin_login_enforces_shared_ip_spray_lockout():
    staff = CaregiverFactory(
        username='synth_round18_spray_staff',
        email='spray18@example.com',
        is_staff=True,
    )

    client = Client()
    with override_settings(
        LOGIN_MAX_FAILURES=5,
        LOGIN_MAX_IP_FAILURES=3,
        TRUSTED_PROXY_IPS=('10.0.0.5',),
    ):
        for idx, forwarded in enumerate(
            (
                '2001:0DB8::77',
                '2001:db8:0:0:0:0:0:77',
                '[2001:DB8::77]:44321',
            )
        ):
            resp = client.post(
                '/admin/login/',
                {'username': f'nope_{idx}', 'password': WRONG_CREDENTIAL},
                REMOTE_ADDR='10.0.0.5',
                HTTP_X_FORWARDED_FOR=forwarded,
            )
            assert resp.status_code == 200

        blocked = client.post(
            '/admin/login/',
            {'username': staff.username, 'password': SYNTHETIC_PASSWORD},
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='2001:db8::77',
        )
        assert blocked.status_code == 429
        assert b'Too many attempts. Try again later.' in blocked.content
        assert '_auth_user_id' not in client.session


def test_admin_login_locked_response_preserves_safe_next_and_drops_external():
    staff = CaregiverFactory(
        username='synth_round18_next_staff',
        email='next18@example.com',
        is_staff=True,
    )
    client = Client()
    with override_settings(LOGIN_MAX_FAILURES=1, LOGIN_MAX_IP_FAILURES=20):
        client.post(
            '/admin/login/',
            {'username': staff.username, 'password': WRONG_CREDENTIAL},
            REMOTE_ADDR='198.51.100.50',
        )
        safe = client.post(
            '/admin/login/?next=/admin/auth/user/',
            {
                'username': staff.username,
                'password': SYNTHETIC_PASSWORD,
                'next': '/admin/auth/user/',
            },
            REMOTE_ADDR='198.51.100.50',
        )
        assert safe.status_code == 429
        assert b'value="/admin/auth/user/"' in safe.content

        unsafe = client.post(
            '/admin/login/',
            {
                'username': staff.username,
                'password': SYNTHETIC_PASSWORD,
                'next': 'https://evil.example/phish',
            },
            REMOTE_ADDR='198.51.100.50',
        )
        assert unsafe.status_code == 429
        assert b'https://evil.example/phish' not in unsafe.content
        assert b'value="/admin/"' in unsafe.content


def test_htmx_unauthenticated_and_rejected_redirects_preserve_next_for_get():
    client = Client()
    anon_portal = client.get('/portal/', HTTP_HX_REQUEST='true')
    assert anon_portal.status_code == 401
    assert anon_portal['HX-Redirect'] == '/login/?next=%2Fportal%2F'

    anon_sessions = client.get('/sessions/?view=all', HTTP_HX_REQUEST='true')
    assert anon_sessions.status_code == 401
    assert anon_sessions['HX-Redirect'] == '/login/?next=%2Fsessions%2F%3Fview%3Dall'

    # Unauthenticated POSTs to GET-capable views keep their page as next.
    post_portal = client.post('/portal/', {'form': 'invite'})
    assert post_portal.status_code == 302
    assert post_portal['Location'] == '/login/?next=%2Fportal%2F'

    hx_post_portal = client.post('/portal/', {'form': 'invite'}, HTTP_HX_REQUEST='true')
    assert hx_post_portal.status_code == 401
    assert hx_post_portal['HX-Redirect'] == '/login/?next=%2Fportal%2F'

    post_password = client.post('/password/')
    assert post_password.status_code == 302
    assert post_password['Location'] == '/login/?next=%2Fpassword%2F'

    # POST-only endpoints redirect back to their parent GET page instead of a 405 URL.
    anon_post = client.post('/sessions/others/', HTTP_HX_REQUEST='true')
    assert anon_post.status_code == 401
    assert anon_post['HX-Redirect'] == '/login/?next=%2Fsessions%2F'

    anon_post_plain = client.post('/sessions/others/')
    assert anon_post_plain.status_code == 302
    assert anon_post_plain['Location'] == '/login/?next=%2Fsessions%2F'

    portal_post_only = client.post(
        '/portal/members/00000000-0000-0000-0000-000000000001/'
    )
    assert portal_post_only.status_code == 302
    assert portal_post_only['Location'] == '/login/?next=%2Fportal%2F'

    revoke_post_only = client.post(
        '/portal/invites/00000000-0000-0000-0000-000000000001/revoke/',
        HTTP_HX_REQUEST='true',
    )
    assert revoke_post_only.status_code == 401
    assert revoke_post_only['HX-Redirect'] == '/login/?next=%2Fportal%2F'

    reissue_post_only = client.post(
        '/portal/invites/00000000-0000-0000-0000-000000000001/reissue/'
    )
    assert reissue_post_only.status_code == 302
    assert reissue_post_only['Location'] == '/login/?next=%2Fportal%2F'

    session = client.session
    session['_auth_user_id'] = '999999'
    session['_auth_user_backend'] = 'django.contrib.auth.backends.ModelBackend'
    session['_auth_user_hash'] = 'stale-session-hash'
    session.save()

    rejected = client.get('/portal/', HTTP_HX_REQUEST='true')
    assert rejected.status_code == 401
    assert rejected['HX-Redirect'] == '/login/?next=%2Fportal%2F'
