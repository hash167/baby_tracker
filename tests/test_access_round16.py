"""Round-16 account review regressions. Synthetic values only."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from tests.factories import CaregiverFactory
from tests.helpers import add_member, login, make_household
from tracker.access import create_invitation, system_actor
from tracker.extra_models import Role

pytestmark = pytest.mark.django_db


def test_system_actor_never_mutates_an_existing_system_user():
    user = CaregiverFactory(
        username='system',
        email='real-system@example.com',
    )
    user.set_password('synthetic-system-password')
    user.is_active = True
    user.is_staff = True
    user.save()
    password = user.password
    with pytest.raises(RuntimeError, match='reserved system account'):
        system_actor()
    user.refresh_from_db()
    assert user.email == 'real-system@example.com'
    assert user.is_active is True
    assert user.is_staff is True
    assert user.password == password
    assert user.check_password('synthetic-system-password')  # nosec B105


def test_portal_session_stores_invite_ids_without_tokens():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round16_admin'
    )
    invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='session-id@example.com',
        role=Role.CAREGIVER,
    )
    client = Client()
    login(client, admin)
    created = client.post(
        '/portal/',
        {'form': 'invite', 'email': 'portal-session@example.com', 'role': 'parent'},
    )
    assert created.status_code == 302
    session = client.session
    assert 'pending_invite_links' not in session
    pending = session.get('pending_invite_ids') or []
    assert pending
    blob = str(dict(session))
    assert token not in blob
    assert '/invite/accept/#' not in blob
    assert invitation.token_hash
    assert token not in invitation.token_hash
    page = client.get('/portal/')
    assert b'/invite/accept/#' in page.content
    assert get_user_model().objects.filter(username='system').count() <= 1
