"""Confirmed delete soft-deletes, clears an open timer, and undo restores."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.diapers import create_diaper
from tracker.extra_models import Role
from tracker.models import AuditEntry, Event
from tracker.sleeps import open_sleep, start_sleep

pytestmark = pytest.mark.django_db


def test_delete_confirms_in_the_edit_sheet_and_undo_restores(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_delete_parent'
    )
    login(client, parent)
    event, _replay = create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='wet',
        occurred_at=timezone.now() - timedelta(minutes=10),
        notes='',
        idempotency_key='delete-diaper',
    )
    sheet = client.get(f'/diapers/sheet/?event={event.pk}')
    body = sheet.content.decode()
    assert 'data-ask-delete' in body
    assert 'Delete this entry?' in body
    assert 'name="intent" value="delete"' in body
    removed = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    text = removed.content.decode()
    assert 'Deleted.' in text
    assert 'Undo' in text
    assert 'close-diaper' in removed.headers['HX-Trigger']
    event.refresh_from_db()
    assert event.deleted_at is not None
    assert Event.objects.filter(pk=event.pk).count() == 0
    assert event.history().filter(action=AuditEntry.Action.DELETE).exists()
    restored = client.post(
        f'/events/{event.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert b'Restored' in restored.content
    event.refresh_from_db()
    assert event.deleted_at is None
    assert Event.objects.filter(pk=event.pk).exists()
    assert event.history().filter(action=AuditEntry.Action.RESTORE).exists()


def test_deleting_an_active_sleep_clears_the_open_flag(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_delete_sleep'
    )
    login(client, parent)
    when = timezone.now() - timedelta(minutes=15)
    event, _replay = start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=when,
        idempotency_key='delete-sleep',
        now=when,
    )
    removed = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert removed.status_code == 200
    event.refresh_from_db()
    assert event.deleted_at is not None
    assert event.sleep_active is False
    assert open_sleep(baby) is None
    replacement, _replay = start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=timezone.now(),
        idempotency_key='replacement-sleep',
    )
    assert replacement.sleep_active is True
    assert replacement.pk != event.pk
