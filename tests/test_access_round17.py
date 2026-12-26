"""Round-17 account review regressions. Synthetic values only."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import Client

from tests.helpers import add_member, make_household, open_invite
from tracker.access import (
    create_invitation,
    invitation_from_token,
    invite_token,
    system_actor,
)
from tracker.extra_models import Role

pytestmark = pytest.mark.django_db


def test_invite_token_stays_stable_after_time_advances():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round17_admin'
    )
    invitation, token = create_invitation(
        actor=admin,
        household=household,
        email='stable-token@example.com',
        role=Role.CAREGIVER,
    )
    with patch('time.time', return_value=time.time() + 5):
        rebuilt = invite_token(invitation)
    assert rebuilt == token
    assert invitation.token_hash
    found = invitation_from_token(rebuilt)
    assert found is not None
    assert found.pk == invitation.pk


def test_accept_prefers_a_newly_posted_invite_over_the_session():
    household, _baby, actor = make_household()
    admin, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round17_switch'
    )
    _first, first_token = create_invitation(
        actor=admin,
        household=household,
        email='first-invite@example.com',
        role=Role.CAREGIVER,
    )
    _second, second_token = create_invitation(
        actor=admin,
        household=household,
        email='second-invite@example.com',
        role=Role.PARENT,
    )
    client = Client()
    opened = open_invite(client, first_token)
    assert b'first-invite@example.com' in opened.content
    switched = open_invite(client, second_token)
    assert b'second-invite@example.com' in switched.content
    assert b'first-invite@example.com' not in switched.content
    page = client.get('/invite/accept/')
    assert b'second-invite@example.com' in page.content
    assert b'invite.js' in page.content
    script = (
        Path(__file__).resolve().parents[1] / 'static' / 'js' / 'invite.js'
    ).read_text()
    assert 'shown.value !== hash' in script
    assert 'hashchange' in script
    assert page['Referrer-Policy'] == 'same-origin'


def test_system_actor_recovers_from_a_concurrent_insert():
    user_model = get_user_model()
    reserved = system_actor()
    calls = {'count': 0}
    original_filter = user_model.objects.filter

    def flaky_filter(*args, **kwargs):
        calls['count'] += 1
        if calls['count'] == 1:
            return original_filter(username='missing-system-race')
        return original_filter(*args, **kwargs)

    def racing_save(self, *args, **kwargs):
        raise IntegrityError('duplicate system username')

    with (
        patch.object(user_model.objects, 'filter', side_effect=flaky_filter),
        patch.object(user_model, 'save', racing_save),
    ):
        recovered = system_actor()
    assert recovered.pk == reserved.pk
    assert recovered.username == 'system'
    assert recovered.is_active is False
