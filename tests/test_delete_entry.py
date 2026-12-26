"""Confirmed delete soft-deletes, clears an open timer, and undo restores."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.diapers import create_diaper
from tracker.extra_models import FeedingSegment, Role
from tracker.feed_sheets import press_side, save_combo
from tracker.feeds import open_feed
from tracker.models import AuditEntry, Event
from tracker.pumps import open_pump, press_pump
from tracker.sleeps import open_sleep, start_sleep

pytestmark = pytest.mark.django_db


def _parent(client, *, username='synth_delete_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent, membership


def test_delete_confirms_in_the_edit_sheet_and_undo_restores(client):
    _household, baby, parent, _membership = _parent(client)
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
    delete_row = event.history().filter(action=AuditEntry.Action.DELETE).get()
    assert delete_row.actor_id == parent.pk
    assert delete_row.seq is not None
    day = baby.household.local_date(event.occurred_at).isoformat()
    after_delete = client.get(f'/timeline/partial/?day={day}').content.decode()
    assert 'Since last diaper: —' in after_delete
    assert 'Diapers this day: Wet 0,' in after_delete
    restored = client.post(
        f'/events/{event.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert b'Restored' in restored.content
    event.refresh_from_db()
    assert event.deleted_at is None
    assert Event.objects.filter(pk=event.pk).exists()
    after_restore = client.get(f'/timeline/partial/?day={day}').content.decode()
    assert 'Since last diaper: —' not in after_restore
    assert 'Diapers this day: Wet 1,' in after_restore
    restore_row = event.history().filter(action=AuditEntry.Action.RESTORE).get()
    assert restore_row.actor_id == parent.pk
    assert restore_row.seq is not None


def test_save_toast_undo_soft_deletes_the_new_entry(client):
    _household, baby, parent, _membership = _parent(
        client, username='synth_undo_parent'
    )
    event, _replay = create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='dry',
        occurred_at=timezone.now() - timedelta(minutes=4),
        notes='',
        idempotency_key='undo-diaper',
    )
    # Editing an existing entry must NOT show delete-based Undo.
    edited = client.post(
        '/diapers/',
        {
            'sheet': '1',
            'event_id': str(event.pk),
            'version': event.version,
            'wet': '0',
            'dirty': '0',
            'dry': '1',
            'occurred_at': event.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'edited dry',
            'idempotency_key': 'undo-diaper-edit',
        },
        HTTP_HX_REQUEST='true',
    )
    assert edited.status_code == 200
    assert b'Undo' not in edited.content
    assert edited.headers.get('HX-Retarget') == '#log-toast'

    # Creating a brand-new entry DOES show Undo, and non-sheet omits HX-Retarget.
    when = (timezone.now() - timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M')
    created = client.post(
        '/diapers/',
        {
            'wet': '1',
            'dirty': '0',
            'dry': '0',
            'occurred_at': when,
            'notes': 'new quick',
            'idempotency_key': 'undo-diaper-new',
        },
        HTTP_HX_REQUEST='true',
    )
    assert created.status_code == 200
    assert b'Undo' in created.content
    assert 'HX-Retarget' not in created.headers
    new_event = Event.objects.exclude(pk=event.pk).get(baby=baby)

    # Missing version on delete returns 409 instead of deleting.
    missing_ver = client.post(
        f'/events/{new_event.pk}/delete/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert missing_ver.status_code == 409
    assert Event.objects.filter(pk=new_event.pk).exists()

    undone = client.post(
        f'/events/{new_event.pk}/delete/',
        {'version': new_event.version},
        HTTP_HX_REQUEST='true',
    )
    assert b'Removed.' in undone.content
    assert b'/restore/' in undone.content
    new_event.refresh_from_db()
    assert new_event.deleted_at is not None
    assert Event.objects.filter(pk=new_event.pk).count() == 0


def test_deleting_an_active_sleep_clears_the_open_flag(client):
    _household, baby, parent, _membership = _parent(
        client, username='synth_delete_sleep'
    )
    when = timezone.now() - timedelta(minutes=15)
    event, _replay = start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=when,
        idempotency_key='delete-sleep',
        now=when,
    )
    event.archive = {'imported_key': 'keep-me'}
    event.save(actor=parent, expected_version=event.version)
    removed = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert removed.status_code == 200
    event.refresh_from_db()
    assert event.deleted_at is not None
    assert event.sleep_active is False
    assert event.archive.get('imported_key') == 'keep-me'
    assert open_sleep(baby) is None
    replacement, _replay = start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=timezone.now(),
        idempotency_key='replacement-sleep',
    )
    assert replacement.sleep_active is True
    assert replacement.pk != event.pk
    restored = client.post(
        f'/events/{event.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert restored.status_code == 200
    assert b'Timer remains stopped.' in restored.content
    event.refresh_from_db()
    assert event.deleted_at is None
    assert event.sleep_active is False
    assert 'stopped_on_delete' not in (event.archive or {})
    assert open_sleep(baby).pk == replacement.pk
    deleted_again = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert deleted_again.status_code == 200
    restored_again = client.post(
        f'/events/{event.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert restored_again.status_code == 200
    assert b'Timer remains stopped.' not in restored_again.content


def test_deleting_running_breast_and_pump_closes_open_timers(client):
    _household, baby, parent, _membership = _parent(
        client, username='synth_delete_timers'
    )
    start = timezone.now() - timedelta(minutes=6)
    feed, _replay = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='delete-feed',
        expected_version=None,
        now=start,
    )
    pump, _replay = press_pump(
        actor=parent,
        baby=baby,
        target='right',
        idempotency_key='delete-pump',
        expected_version=None,
        now=start,
    )
    feed_removed = client.post(
        f'/events/{feed.pk}/delete/',
        {'version': feed.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert feed_removed.status_code == 200
    feed.refresh_from_db()
    assert feed.deleted_at is not None
    assert feed.feed_state == Event.FeedState.FINISHED
    assert feed.feed_ended_at is not None
    assert open_feed(baby) is None
    assert not FeedingSegment.objects.filter(
        session=feed, ended_at__isnull=True
    ).exists()
    pump_removed = client.post(
        f'/events/{pump.pk}/delete/',
        {'version': pump.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert pump_removed.status_code == 200
    pump.refresh_from_db()
    assert pump.deleted_at is not None
    assert pump.feed_state == Event.FeedState.FINISHED
    assert pump.archive['running'] == ''
    assert open_pump(baby) is None
    replacement, _replay = press_side(
        actor=parent,
        baby=baby,
        side='right',
        idempotency_key='replacement-feed',
        expected_version=None,
    )
    assert replacement.feed_state == Event.FeedState.ACTIVE
    restored = client.post(
        f'/events/{feed.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert restored.status_code == 200
    feed.refresh_from_db()
    assert feed.deleted_at is None
    assert feed.feed_state == Event.FeedState.FINISHED
    assert open_feed(baby).pk == replacement.pk


def test_delete_and_restore_are_household_scoped_and_role_checked(client):
    household, baby, parent, _membership = _parent(
        client, username='synth_delete_scope'
    )
    caregiver, _care = add_member(
        household, Role.CAREGIVER, actor=parent, username='synth_delete_care'
    )
    own, _replay = create_diaper(
        actor=caregiver,
        baby=baby,
        diaper_type='wet',
        occurred_at=timezone.now() - timedelta(minutes=8),
        notes='care note',
        idempotency_key='care-diaper',
    )
    other_event, _replay = create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='dirty',
        occurred_at=timezone.now() - timedelta(minutes=7),
        notes='parent note',
        idempotency_key='parent-diaper',
    )
    client.logout()
    login(client, caregiver)
    denied = client.post(
        f'/events/{other_event.pk}/delete/',
        {'version': other_event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert denied.status_code == 403
    other_event.refresh_from_db()
    assert other_event.deleted_at is None
    removed = client.post(
        f'/events/{own.pk}/delete/',
        {'version': own.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert removed.status_code == 200
    assert b'Deleted.' in removed.content
    assert b'Undo' not in removed.content
    own.refresh_from_db()
    assert own.deleted_at is not None
    restore_denied = client.post(
        f'/events/{own.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert restore_denied.status_code == 403
    own.refresh_from_db()
    assert own.deleted_at is not None

    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_delete_outsider'
    )
    foreign, _replay = create_diaper(
        actor=outsider,
        baby=other_baby,
        diaper_type='wet',
        occurred_at=timezone.now() - timedelta(minutes=3),
        notes='foreign',
        idempotency_key='foreign-delete',
    )
    client.logout()
    login(client, parent)
    stolen = client.post(
        f'/events/{foreign.pk}/delete/',
        {'version': foreign.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 404
    foreign.refresh_from_db()
    assert foreign.deleted_at is None
    client.logout()
    login(client, outsider)
    client.post(
        f'/events/{foreign.pk}/delete/',
        {'version': foreign.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    client.logout()
    login(client, parent)
    stolen_restore = client.post(
        f'/events/{foreign.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert stolen_restore.status_code == 404
    foreign.refresh_from_db()
    assert foreign.deleted_at is not None


def test_combo_delete_and_restore_keep_both_entries_together(client):
    _household, baby, parent, _membership = _parent(
        client, username='synth_delete_combo'
    )
    when = timezone.now() - timedelta(minutes=12)
    feed, bottle, _replayed = save_combo(
        actor=parent,
        baby=baby,
        occurred_at=when,
        left_seconds=180,
        right_seconds=60,
        bottle_type='formula',
        volume='50',
        unit='ml',
        notes='combo pair',
        idempotency_key='delete-combo',
        now=when,
    )
    removed = client.post(
        f'/events/{feed.pk}/delete/',
        {'version': feed.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert removed.status_code == 200
    feed.refresh_from_db()
    bottle.refresh_from_db()
    assert feed.deleted_at is not None
    assert bottle.deleted_at is not None
    assert Event.objects.filter(pk__in=[feed.pk, bottle.pk]).count() == 0
    restored = client.post(
        f'/events/{feed.pk}/restore/',
        {},
        HTTP_HX_REQUEST='true',
    )
    assert restored.status_code == 200
    assert b'Timer remains stopped.' not in restored.content
    feed.refresh_from_db()
    bottle.refresh_from_db()
    assert feed.deleted_at is None
    assert bottle.deleted_at is None
    assert Event.objects.filter(pk__in=[feed.pk, bottle.pk]).count() == 2
