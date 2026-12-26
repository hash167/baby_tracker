"""Round-10 account review regressions. Synthetic values only."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.test import Client

from tests.helpers import add_member, login, make_household
from tracker.access import update_membership
from tracker.extra_models import AccountControl, Role

pytestmark = pytest.mark.django_db


def test_signed_in_invite_logout_returns_to_accept():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_invite_logout'
    )
    client = Client()
    login(client, user)
    page = client.get('/invite/accept/')
    assert page.status_code == 200
    assert b'name="next"' in page.content
    assert b'value="/invite/accept/"' in page.content
    assert b'invite.js' in page.content
    signed_out = client.post('/logout/', {'next': '/invite/accept/'})
    assert signed_out.status_code == 302
    assert signed_out['Location'] == '/invite/accept/'
    again = client.get('/invite/accept/')
    assert again.status_code == 200
    assert b'id="invite-token"' in again.content
    assert b'invite.js' in again.content
    script = (
        Path(__file__).resolve().parents[1] / 'static' / 'js' / 'invite.js'
    ).read_text()
    assert 'pending_invite_token' in script
    assert 'sessionStorage' in script


def test_logout_rejects_an_external_next_url():
    household, _baby, actor = make_household()
    user, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_logout_next'
    )
    client = Client()
    login(client, user)
    signed_out = client.post('/logout/', {'next': 'https://evil.example/phish'})
    assert signed_out.status_code == 302
    assert signed_out['Location'] == '/login/'


def test_membership_reactivation_respects_a_separate_django_disable():
    household, _baby, actor = make_household()
    admin, _admin_membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_round10_admin'
    )
    parent, membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_round10_parent'
    )
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.PARENT,
        is_active=False,
    )
    parent.refresh_from_db()
    control = AccountControl.objects.get(user=parent)
    assert parent.is_active is False
    assert control.disabled_by_membership is True
    membership.refresh_from_db()
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.PARENT,
        is_active=True,
    )
    parent.refresh_from_db()
    control.refresh_from_db()
    assert parent.is_active is True
    assert control.disabled_by_membership is False

    parent.is_active = False
    parent.save(update_fields=['is_active'])
    membership.refresh_from_db()
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.CAREGIVER,
        is_active=True,
    )
    parent.refresh_from_db()
    assert parent.is_active is False

    membership.refresh_from_db()
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.CAREGIVER,
        is_active=False,
    )
    parent.refresh_from_db()
    control.refresh_from_db()
    assert parent.is_active is False
    assert control.disabled_by_membership is False
    membership.refresh_from_db()
    update_membership(
        actor=admin,
        membership=membership,
        role=Role.CAREGIVER,
        is_active=True,
    )
    parent.refresh_from_db()
    control.refresh_from_db()
    assert parent.is_active is False
    assert control.disabled_by_membership is False
