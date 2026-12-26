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
from tracker.exporting import csv_for_household, csv_safe, json_for_household
from tracker.extra_models import Role
from tracker.feed_sheets import save_solids
from tracker.feeds import create_manual_feed
from tracker.models import BabyProfile, Event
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


def test_export_skips_soft_deleted_babies_and_other_households():
    household, baby, actor = make_household(baby_name='Synth One')
    other_baby = BabyProfile(household=household, name='Synth Gone')
    other_baby.save(actor=actor)
    gone = Event(
        baby=other_baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=_when(15),
        recorded_at=_when(15),
        notes='deleted baby note',
    )
    gone.save(actor=actor)
    other_baby.delete(actor=actor, expected_version=other_baby.version)
    other, other_home_baby, other_actor = make_household(baby_name='Synth Two')
    create_diaper(
        actor=other_actor,
        baby=other_home_baby,
        diaper_type='wet',
        occurred_at=_when(5),
        notes='other household note',
        idempotency_key='export-other-unit',
        now=_when(5),
    )
    csv_text = csv_for_household(household)
    json_text = json_for_household(household)
    assert 'Synth One' in csv_text
    assert 'Synth Gone' not in csv_text
    assert 'deleted baby note' not in csv_text
    assert 'Synth Two' not in csv_text
    assert 'other household note' not in csv_text
    payload = json.loads(json_text)
    names = {row['name'] for row in payload['babies']}
    notes = {row['notes'] for row in payload['events']}
    assert names == {'Synth One'}
    assert 'deleted baby note' not in notes
    assert 'other household note' not in notes
    assert payload['household']['id'] == str(household.pk)
    assert str(other.pk) not in json_text


def test_csv_escapes_formula_injection_prefixes():
    household, baby, actor = make_household(baby_name='=Synth Formula')
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=_when(8),
        notes='=CMD|"/C calc"!A0',
        idempotency_key='export-formula',
        now=_when(8),
    )
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dry',
        occurred_at=_when(7),
        notes='+SUM(1,1)',
        idempotency_key='export-formula-plus',
        now=_when(7),
    )
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dirty',
        occurred_at=_when(6),
        notes='@HYPERLINK("http://example.test")',
        idempotency_key='export-formula-at',
        now=_when(6),
    )
    text = csv_for_household(household)
    rows = _rows(text)
    assert rows[0]['Profile Name'] == "'=Synth Formula"
    notes = {row['Note'] for row in rows if row['Note']}
    assert '\'=CMD|"/C calc"!A0' in notes
    assert "'+SUM(1,1)" in notes
    assert '\'@HYPERLINK("http://example.test")' in notes
    assert csv_safe('=1+1') == "'=1+1"
    assert csv_safe('plain note') == 'plain note'
    assert csv_safe('-12') == "'-12"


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
    assert other.pk != household.pk


def test_json_export_has_fields_and_no_secrets(client):
    household, baby, admin = make_household(baby_name='Synth One')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_json_parent'
    )
    _fill(household, baby, parent)
    other, other_baby, other_actor = make_household(baby_name='Synth Two')
    create_diaper(
        actor=other_actor,
        baby=other_baby,
        diaper_type='wet',
        occurred_at=_when(5),
        notes='other household json note',
        idempotency_key='export-json-other',
        now=_when(5),
    )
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
    assert 'other household json note' not in notes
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
    assert str(other.pk) not in raw


def test_caregiver_can_export_and_account_page_links_downloads(client):
    household, baby, admin = make_household(baby_name='Synth One')
    caregiver, _membership = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_export_caregiver'
    )
    create_diaper(
        actor=caregiver,
        baby=baby,
        diaper_type='wet',
        occurred_at=_when(4),
        notes='caregiver export note',
        idempotency_key='export-caregiver',
        now=_when(4),
    )
    login(client, caregiver)
    account = client.get('/sessions/')
    assert account.status_code == 200
    body = account.content.decode()
    assert 'Export CSV (Nara format)' in body
    assert 'Export JSON' in body
    assert 'href="/export.csv"' in body
    assert 'href="/export.json"' in body
    csv_download = client.get('/export.csv')
    json_download = client.get('/export.json')
    assert csv_download.status_code == 200
    assert json_download.status_code == 200
    assert 'caregiver export note' in csv_download.content.decode()
    assert client.post('/export.csv').status_code == 405
    assert client.post('/export.json').status_code == 405


def test_parent_import_page_links_csv_export(client):
    household, _baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_export_import_parent'
    )
    login(client, parent)
    home = client.get('/import/')
    assert home.status_code == 200
    assert 'href="/export.csv"' in home.content.decode()


def test_csv_survives_unparseable_imported_numbers():
    household, baby, actor = make_household()
    bottle = Event(
        baby=baby,
        kind=Event.Kind.BOTTLE,
        occurred_at=_when(12),
        recorded_at=_when(12),
        notes='bad bottle volume',
        archive={
            'bottle_type': 'formula',
            'formula_name': 'Synth Formula',
            'volume': {'amount': 'abc', 'unit': 'ml', 'ml': None},
            'breast_milk': {'amount': '30', 'unit': 'ml', 'ml': 30},
            'formula': {'amount': '60', 'unit': 'ml', 'ml': 60},
        },
    )
    bottle.save(actor=actor)
    sleep = Event(
        baby=baby,
        kind=Event.Kind.SLEEP,
        occurred_at=_when(11),
        recorded_at=_when(11),
        notes='bad sleep duration',
        archive={'duration_seconds': 'inf', 'ended_at': _when(10).isoformat()},
    )
    sleep.save(actor=actor)
    text = csv_for_household(household)
    rows = _rows(text)
    bottle_row = next(row for row in rows if row['Note'] == 'bad bottle volume')
    assert bottle_row['[Bottle Feed] Volume'] == 'abc'
    assert bottle_row['[Bottle Feed] Formula Name'] == 'Synth Formula'
    assert bottle_row['[Bottle Feed] Breast Milk Volume'] == '30'
    assert bottle_row['[Bottle Feed] Breast Milk Volume Unit'] == 'ml'
    assert bottle_row['[Bottle Feed] Formula Volume'] == '60'
    assert bottle_row['[Bottle Feed] Formula Volume Unit'] == 'ml'
    sleep_row = next(row for row in rows if row['Note'] == 'bad sleep duration')
    assert sleep_row['[Sleep] Duration (Seconds)'] != 'inf'


def test_csv_keeps_dash_activity_keys_and_round_trips_formula_notes():
    household, baby, actor = make_household()
    imported = Event(
        baby=baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=_when(9),
        recorded_at=_when(9),
        notes='- spat up',
        source_system='nara',
        source_activity_id='-NxSynthKey1',
    )
    imported.save(actor=actor)
    quoted_formula = Event(
        baby=baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=_when(10),
        recorded_at=_when(10),
        notes="'=hello",
        source_system='nara',
        source_activity_id='act-quoted-formula',
    )
    quoted_formula.save(actor=actor)
    text = csv_for_household(household)
    rows = _rows(text)
    row = next(item for item in rows if item['_activityKey'] == "'-NxSynthKey1")
    assert row['Note'] == "'- spat up"
    quoted_row = next(
        item for item in rows if item['_activityKey'] == 'act-quoted-formula'
    )
    assert quoted_row['Note'] == "''=hello"
    before = Event.objects.filter(household=household).count()
    batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=text,
        filename='synthetic-dash-key.csv',
    )
    commit_batch(batch, actor=actor)
    imported.refresh_from_db()
    quoted_formula.refresh_from_db()
    assert Event.objects.filter(household=household).count() == before
    assert imported.notes == '- spat up'
    assert imported.source_activity_id == '-NxSynthKey1'
    assert quoted_formula.notes == "'=hello"

    # Original Nara exports (non-bt-family) must keep literal leading apostrophes.
    original_nara = (
        'Type,Start Date/time,Time Zone,_familyKey,_activityKey,[Diaper] Status,Note\n'
        "Diaper,2026-06-15 16:00:00,UTC,nara-fam-1,act-nara-literal,Wet,'- literal\n"
    )
    nara_batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=original_nara,
        filename='nara-original.csv',
    )
    commit_batch(nara_batch, actor=actor)
    nara_event = Event.objects.get(source_activity_id='act-nara-literal')
    assert nara_event.notes == "'- literal"

    zero_med = Event(
        baby=baby,
        kind=Event.Kind.MEDICAL,
        occurred_at=_when(11),
        recorded_at=_when(11),
        archive={'name': 'Temp check', 'dose': 0, 'temperature': 0},
        source_system='nara',
        source_activity_id='act-zero-med',
    )
    zero_med.save(actor=actor)
    zero_rows = _rows(csv_for_household(household))
    zero_row = next(
        item for item in zero_rows if item['_activityKey'] == 'act-zero-med'
    )
    assert zero_row['[Medical] Dose'] == '0'
    assert zero_row['[Temperature] Value'] == '0'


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
