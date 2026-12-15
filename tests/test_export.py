"""Nara CSV and JSON exports stay inside one household."""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.bottles import create_bottle
from tracker.diapers import create_diaper
from tracker.exporting import csv_for_household
from tracker.extra_models import Role
from tracker.feed_sheets import save_solids
from tracker.feeds import create_manual_feed
from tracker.models import Event
from tracker.nara import commit_batch, stage_text
from tracker.pumps import save_pump
from tracker.sleeps import save_sleep

pytestmark = pytest.mark.django_db


def _when(minutes):
    return timezone.now() - timedelta(minutes=minutes)


def _fill(household, baby, actor):
    start = _when(180)
    end = start + timedelta(minutes=40)
    save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=end,
        notes='synthetic sleep',
        idempotency_key='export-sleep',
        now=end,
    )
    create_manual_feed(
        actor=actor,
        baby=baby,
        occurred_at=_when(150),
        left_seconds=600,
        right_seconds=120,
        start_side='left',
        end_side='right',
        notes='synthetic feed',
        idempotency_key='export-feed',
        now=_when(150),
    )
    create_bottle(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=_when(120),
        notes='synthetic bottle',
        idempotency_key='export-bottle',
        now=_when(120),
    )
    save_solids(
        actor=actor,
        baby=baby,
        foods='peas',
        amount='2 tbsp',
        reaction='',
        occurred_at=_when(100),
        notes='synthetic solids',
        idempotency_key='export-solids',
        now=_when(100),
    )
    save_pump(
        actor=actor,
        baby=baby,
        occurred_at=_when(80),
        mode='sides',
        notes='synthetic pump',
        left_ml='30',
        right_ml='50',
        total_ml='',
        total_seconds=600,
        idempotency_key='export-pump',
        now=_when(80),
    )
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='both',
        occurred_at=_when(60),
        notes='synthetic diaper',
        idempotency_key='export-diaper',
        texture='mushy',
        color='brown',
        blowout=True,
        rash=False,
        now=_when(60),
    )
    first = Event(
        baby=baby,
        kind=Event.Kind.BABY_FIRST,
        occurred_at=_when(40),
        recorded_at=_when(40),
        notes='synthetic first',
        archive={'milestone': 'Rolled over'},
    )
    first.save(actor=actor)
    removed, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=_when(20),
        notes='gone from the export',
        idempotency_key='export-deleted',
        now=_when(20),
    )
    removed.delete(actor=actor, expected_version=removed.version)
    imported = Event(
        baby=baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=_when(10),
        recorded_at=_when(10),
        notes='synthetic imported',
        source_system='nara',
        source_activity_id='act-export-1',
    )
    imported.save(actor=actor)
    return household


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def test_csv_covers_each_kind_and_skips_deleted_rows():
    household, baby, actor = make_household(baby_name='Synth One')
    _fill(household, baby, actor)
    text = csv_for_household(household)
    rows = _rows(text)
    assert rows[0]['Type'] == 'Profile'
    assert rows[0]['Profile Name'] == 'Synth One'
    assert rows[0]['Time Zone'] == 'UTC'
    by_note = {row['Note']: row for row in rows if row['Note']}
    sleep = by_note['synthetic sleep']
    assert sleep['Type'] == 'Sleep'
    assert sleep['[Sleep] Duration (Seconds)'] == '2400'
    assert sleep['Start Date/time (Epoch)']
    assert sleep['_activityKey'].startswith('bt-')
    feed = by_note['synthetic feed']
    assert feed['Type'] == 'Breastfeed'
    assert feed['[Breastfeed] Left Duration (Seconds)'] == '600'
    assert feed['[Breastfeed] Right Duration (Seconds)'] == '120'
    assert feed['[Breastfeed] Start Side'] == 'left.nonTimer'
    bottle = by_note['synthetic bottle']
    assert bottle['Type'] == 'Bottle Feed'
    assert bottle['[Bottle Feed] Type'] == 'Formula'
    assert bottle['[Bottle Feed] Volume'] == '90'
    assert bottle['[Bottle Feed] Volume Unit'] == 'ml'
    solids = by_note['synthetic solids']
    assert solids['Type'] == 'Solids'
    assert solids['[Solids] Foods'] == 'peas'
    pump = by_note['synthetic pump']
    assert pump['Type'] == 'Pump'
    assert pump['[Pump] Left Volume'] == '30'
    assert pump['[Pump] Right Volume'] == '50'
    assert pump['[Pump] Total Volume'] == '80'
    diaper = by_note['synthetic diaper']
    assert diaper['Type'] == 'Diaper'
    assert diaper['[Diaper] Type'] == 'Dirty Wet'
    assert diaper['[Diaper] Dirty Texture'] == 'mushy'
    assert diaper['[Diaper] Dirty Color'] == 'brown'
    assert 'blowout' in diaper['[Diaper] Detail']
    first = by_note['synthetic first']
    assert first['Type'] == 'Baby First'
    assert first['[Baby First] Baby First'] == 'Rolled over'
    imported = by_note['synthetic imported']
    assert imported['_activityKey'] == 'act-export-1'
    assert 'gone from the export' not in text
    stamps = [row['Start Date/time'] for row in rows if row['Type'] != 'Profile']
    assert stamps == sorted(stamps, reverse=True)


def test_export_queries_stay_flat_as_rows_grow():
    household, baby, actor = make_household()
    when = _when(30)
    for index in range(30):
        event = Event(
            baby=baby,
            kind=Event.Kind.DIAPER,
            diaper_type='wet',
            occurred_at=when - timedelta(minutes=index),
            recorded_at=when,
            notes=f'synthetic bulk {index}',
        )
        event.save(actor=actor)
    with CaptureQueriesContext(connection) as captured:
        csv_for_household(household)
    assert len(captured) <= 8


def test_csv_download_is_private_to_the_household(client, caplog):
    household, baby, admin = make_household(baby_name='Synth One')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_export_parent'
    )
    _fill(household, baby, parent)
    other, other_baby, other_actor = make_household(baby_name='Synth Two')
    create_diaper(
        actor=other_actor,
        baby=other_baby,
        diaper_type='wet',
        occurred_at=_when(5),
        notes='other household note',
        idempotency_key='export-other',
        now=_when(5),
    )
    anonymous = client.get('/export.csv')
    assert anonymous.status_code == 302
    assert '/login/' in anonymous['Location']
    login(client, parent)
    caplog.clear()
    downloaded = client.get('/export.csv')
    assert downloaded.status_code == 200
    assert downloaded['Content-Type'].startswith('text/csv')
    assert 'charset=utf-8' in downloaded['Content-Type']
    assert downloaded['Cache-Control'] == 'no-store'
    assert downloaded['Content-Disposition'].startswith(
        'attachment; filename="baby-tracker-export-'
    )
    assert downloaded['Content-Disposition'].endswith('.csv"')
    body = downloaded.content.decode()
    assert 'Synth One' in body
    assert 'Synth Two' not in body
    assert 'other household note' not in body
    assert 'synthetic sleep' not in caplog.text
    assert 'Synth One' not in caplog.text


def test_json_export_has_fields_and_no_secrets(client):
    household, baby, admin = make_household(baby_name='Synth One')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_json_parent'
    )
    _fill(household, baby, parent)
    login(client, parent)
    downloaded = client.get('/export.json')
    assert downloaded.status_code == 200
    assert downloaded['Content-Type'].startswith('application/json')
    assert downloaded['Cache-Control'] == 'no-store'
    assert 'baby-tracker-export-' in downloaded['Content-Disposition']
    assert downloaded['Content-Disposition'].endswith('.json"')
    payload = json.loads(downloaded.content.decode())
    assert payload['household']['timezone'] == 'UTC'
    assert payload['babies'][0]['name'] == 'Synth One'
    kinds = {row['kind'] for row in payload['events']}
    assert {
        'sleep',
        'feed',
        'bottle',
        'solids',
        'pump',
        'diaper',
        'baby_first',
    } <= kinds
    notes = {row['notes'] for row in payload['events']}
    assert 'gone from the export' not in notes
    diaper = next(
        row for row in payload['events'] if row['notes'] == 'synthetic diaper'
    )
    assert diaper['archive']['dirty_texture'] == 'mushy'
    assert diaper['archive']['blowout'] is True
    raw = downloaded.content.decode()
    assert parent.password not in raw
    assert 'pbkdf2' not in raw
    assert client.session.session_key not in raw
    assert 'secret' not in raw.lower()


def test_csv_round_trip_does_not_duplicate_events():
    household, baby, actor = make_household(baby_name='Synth One')
    _fill(household, baby, actor)
    before = Event.objects.filter(household=household).count()
    text = csv_for_household(household)
    batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=text,
        filename='synthetic-export.csv',
    )
    commit_batch(batch, actor=actor)
    assert Event.objects.filter(household=household).count() == before
    assert Event.all_objects.filter(notes='gone from the export').exists()
    solids = Event.objects.get(notes='synthetic solids')
    assert solids.kind == Event.Kind.SOLIDS
    assert solids.archive['foods'] == 'peas'
