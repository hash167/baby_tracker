"""Round-13 account review regressions. Synthetic values only."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory

from tests.factories import CaregiverFactory
from tests.helpers import add_member, login, make_household
from tracker.access import accept_invitation, bind_session, create_invitation
from tracker.extra_models import AccountControl, Role
from tracker.models import Household

pytestmark = pytest.mark.django_db


def test_accept_refuses_when_a_username_matches_the_invite_email():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round13_admin'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='taken-handle@example.com',
        role=Role.CAREGIVER,
    )
    CaregiverFactory(
        username='taken-handle@example.com',
        email='other-handle@example.com',
    )
    with pytest.raises(ValidationError, match='already exists'):
        accept_invitation(token=token, password='synthetic-pass-word-1')  # nosec B106
    assert (
        not get_user_model().objects.filter(email='taken-handle@example.com').exists()
    )


def test_invite_password_is_checked_against_the_real_username():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round13_similar'
    )
    _invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='similarname@example.com',
        role=Role.CAREGIVER,
    )
    with pytest.raises(ValidationError, match='similar'):
        accept_invitation(token=token, password='similarname')  # nosec B106
    assert not get_user_model().objects.filter(email='similarname@example.com').exists()


def test_revoke_other_sessions_cycles_the_current_session_key():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_round13_cycle'
    )
    keeper = Client()
    other = Client()
    login(keeper, user)
    login(other, user)
    before = keeper.session.session_key
    revoked = keeper.post('/sessions/others/')
    assert revoked.status_code == 302
    keeper.session.load()
    assert keeper.session.session_key != before
    assert keeper.get('/sessions/').status_code == 200
    assert other.get('/sessions/').status_code == 302


def test_bind_session_reads_the_locked_generation():
    household, _baby, actor = make_household()
    user, membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_round13_bind'
    )
    control = AccountControl.objects.get(user=user)
    control.generation = 4
    control.save(update_fields=['generation'])
    request = RequestFactory().get('/')
    request.session = Client().session
    bind_session(request, user, membership)
    assert request.session['session_generation'] == 4


def test_normal_saves_still_require_an_actor():
    actor = CaregiverFactory(username='synth_round13_actor')
    household = Household(name='Round 13 household', timezone='UTC')
    with pytest.raises(TypeError, match='saved user'):
        household.save()
    household.save(actor=actor)
    household.name = 'Renamed household'
    with pytest.raises(TypeError, match='saved user'):
        household.save(expected_version=household.version)
