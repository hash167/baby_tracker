"""Baby First rows import as their own kind and show the milestone."""

from __future__ import annotations

import csv
import io
import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import ImportRow, Role
from tracker.models import Event
from tracker.nara import commit_batch, parse_csv, stage_text

pytestmark = pytest.mark.django_db


def _csv(when) -> str:
    wall = when.strftime('%Y-%m-%d %H:%M:%S')
    epoch = str(int(when.timestamp() * 1000))
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=[
            'Type',
            'Profile Name',
            'Start Date/time',
            'Start Date/time (Epoch)',
            'Created By Caregiver',
            'Note',
            'Time Zone',
            '_activityKey',
            '[Baby First] Baby First',
        ],
    )
    writer.writeheader()
    writer.writerow(
        {
            'Type': 'Baby First',
            'Profile Name': 'Synth Baby',
            'Start Date/time': wall,
            'Start Date/time (Epoch)': epoch,
            'Created By Caregiver': 'Caregiver One',
            'Note': 'synthetic milestone note',
            'Time Zone': 'UTC',
            '_activityKey': 'act-first-1',
            '[Baby First] Baby First': 'Rolled over',
        }
    )
    return buffer.getvalue()


def test_baby_first_imports_as_ok_and_shows_on_history(client, caplog):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_first_parent'
    )
    when = timezone.now().astimezone(timezone.UTC).replace(microsecond=0) - timedelta(
        minutes=30
    )
    text = _csv(when)
    caplog.set_level(logging.INFO)
    parsed = parse_csv(io.StringIO(text))
    assert len(parsed) == 1
    assert parsed[0].classification == ImportRow.Classification.OK
    assert parsed[0].warnings == []
    assert parsed[0].mapped['kind'] == Event.Kind.BABY_FIRST
    assert parsed[0].mapped['archive']['milestone'] == 'Rolled over'
    assert parsed[0].mapped['caregiver_name'] == 'Caregiver One'
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=text,
        filename='synthetic_baby_first.csv',
    )
    row = batch.rows.get()
    assert row.classification == ImportRow.Classification.OK
    assert row.record_type == 'Baby First'
    commit_batch(batch, actor=parent)
    event = Event.objects.get(source_activity_id='act-first-1')
    assert event.kind == Event.Kind.BABY_FIRST
    assert event.archive['milestone'] == 'Rolled over'
    assert event.notes == 'synthetic milestone note'
    assert event.attributed_name == 'Caregiver One'
    assert 'synthetic milestone note' not in caplog.text
    assert 'Rolled over' not in caplog.text
    login(client, parent)
    page = client.get('/timeline/')
    assert page.status_code == 200
    body = page.content.decode()
    assert 'Baby First · Rolled over' in body
    edited = client.post(
        f'/events/{event.pk}/edit/',
        {
            'version': event.version,
            'occurred_at': when.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'edited milestone',
        },
    )
    assert edited.status_code == 302
    event.refresh_from_db()
    assert event.notes == 'edited milestone'
    form = client.get(f'/events/{event.pk}/edit/')
    assert b'Delete this entry?' in form.content
    removed = client.post(
        f'/events/{event.pk}/delete/',
        {'version': event.version, 'intent': 'delete'},
        HTTP_HX_REQUEST='true',
    )
    assert b'Deleted.' in removed.content
    event.refresh_from_db()
    assert event.deleted_at is not None
