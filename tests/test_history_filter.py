"""History type chips, rolling ranges, and 200-row paging."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.bottles import ML_PER_FLOZ
from tracker.extra_models import FeedingSegment, Role
from tracker.models import Event
from tracker.summary import (
    HISTORY_PAGE_SIZE,
    events_in_range,
    range_bounds,
    range_summary,
    slice_history,
    summarize_history,
)

pytestmark = pytest.mark.django_db
UTC = timezone.utc
NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)


def _save(actor, baby, **fields):
    when = fields.pop('occurred_at')
    event = Event(baby=baby, occurred_at=when, **fields)
    event.save(actor=actor)
    return event


def _parent(client, *, username='synth_history_filter'):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def _row(actor, baby, kind, note, **extra):
    when = dj_timezone.now() - timedelta(minutes=20)
    return _save(actor, baby, kind=kind, occurred_at=when, notes=note, **extra)


def test_page_size_is_two_hundred():
    assert HISTORY_PAGE_SIZE == 200


def test_each_card_filter_keeps_only_that_kind(client):
    _household, baby, parent = _parent(client)
    _row(parent, baby, Event.Kind.PUMP, 'filter pump note')
    _row(parent, baby, Event.Kind.DIAPER, 'filter diaper note', diaper_type='wet')
    _row(parent, baby, Event.Kind.SLEEP, 'filter sleep note')
    _row(parent, baby, Event.Kind.FEED, 'filter breast note')
    _row(parent, baby, Event.Kind.BOTTLE, 'filter bottle note')
    _row(
        parent, baby, Event.Kind.SOLIDS, 'filter solids note', archive={'foods': 'peas'}
    )
    gone = _row(parent, baby, Event.Kind.PUMP, 'filter deleted pump')
    gone.delete(actor=parent, expected_version=gone.version)

    pump = client.get('/history/?kind=pump')
    assert pump.status_code == 200
    text = pump.content.decode()
    assert 'filter pump note' in text
    assert 'aria-current="page">Pump' in text
    assert 'filter diaper note' not in text
    assert 'filter deleted pump' not in text
    feed = client.get('/timeline/?kind=feed').content.decode()
    assert 'filter breast note' in feed
    assert 'filter bottle note' in feed
    assert 'filter solids note' in feed
    assert 'filter pump note' not in feed
    diaper = client.get('/history/?kind=diaper').content.decode()
    assert 'filter diaper note' in diaper and 'filter pump note' not in diaper
    sleep = client.get('/history/?kind=SLEEP').content.decode()
    assert 'filter sleep note' in sleep and 'filter diaper note' not in sleep
    invalid = client.get('/history/?kind=nope').content.decode()
    assert 'aria-current="page">All' in invalid
    assert 'filter pump note' in invalid and 'filter sleep note' in invalid
    partial = client.get('/timeline/partial/?range=24h&kind=pump').content.decode()
    assert 'filter pump note' in partial and 'filter diaper note' not in partial
    assert 'kind=pump' in partial


def test_ranges_paging_soft_delete_and_household_isolation(client, monkeypatch):
    household, baby, parent = _parent(client, username='synth_history_range')
    now = dj_timezone.now()
    recent = _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=now - timedelta(hours=1),
        notes='range wet',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=now - timedelta(hours=30),
        notes='range dry',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=now - timedelta(days=20),
        notes='month pump',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=datetime(2019, 1, 2, tzinfo=UTC),
        notes='ancient row',
    )
    gone = _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=now - timedelta(minutes=5),
        notes='deleted range row',
    )
    gone.delete(actor=parent, expected_version=gone.version)
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_other_range'
    )
    _save(
        outsider,
        other_baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=now - timedelta(hours=1),
        notes='OtherHouseNoteQq',
    )

    page = client.get('/history/')
    body = page.content.decode()
    assert page.status_code == 200
    assert 'Last 24 hours' in body
    assert 'range wet' in body
    assert 'range dry' not in body
    assert 'deleted range row' not in body
    assert 'OtherHouseNoteQq' not in body
    assert 'id="diaper-total">1<' in body

    wider = client.get('/timeline/partial/?range=48h').content.decode()
    assert 'Last 48 hours' in wider
    assert 'range wet' in wider and 'range dry' in wider
    month = client.get('/history/?range=30d').content.decode()
    assert 'Last 30 days' in month
    assert 'month pump' in month and 'ancient row' not in month
    everything = client.get('/history/?range=all&kind=sleep').content.decode()
    assert 'All time' in everything and 'ancient row' in everything
    assert 'month pump' not in everything
    fallback = client.get('/history/?range=14d').content.decode()
    assert 'Last 24 hours' in fallback

    start, end = range_bounds(household, '30d', now=NOW)
    assert end == NOW and start == NOW - timedelta(days=30)
    all_start, all_end = range_bounds(household, 'all', now=NOW)
    assert all_start == datetime(1970, 1, 1, tzinfo=UTC) and all_end == NOW
    with pytest.raises(ValueError):
        range_bounds(household, '14d', now=NOW)

    rows = list(events_in_range(baby, '24h', now=now))
    assert recent.pk in {event.pk for event in rows}
    assert gone.pk not in {event.pk for event in rows}
    assert all(event.household_id == baby.household_id for event in rows)
    summary = range_summary(rows)
    assert summary['diapers']['wet'] == 1
    assert summary['diapers']['dirty'] == 0

    monkeypatch.setattr('tracker.views.HISTORY_PAGE_SIZE', 1)
    first = client.get('/history/?range=all')
    first_body = first.content.decode()
    assert 'Load more' in first_body
    marker = 'before='
    start_at = first_body.index(marker) + len(marker)
    before = first_body[start_at : first_body.index('&amp;more=1', start_at)]
    older = client.get(f'/timeline/partial/?range=all&before={before}&more=1')
    assert older.status_code == 200
    older_body = older.content.decode()
    assert 'range wet' not in older_body
    junk = client.get('/history/?range=all&before=not-a-uuid')
    assert junk.status_code == 200
    page_rows, next_before = slice_history(
        events_in_range(baby, 'all', now=now), limit=1, baby=baby
    )
    assert len(page_rows) == 1 and next_before == str(page_rows[0].pk)


def test_range_feed_counts_once_and_login_gates(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_range_feed'
    )
    feed = _save(
        parent,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.FINISHED,
        feed_source=Event.FeedSource.TIMER,
        occurred_at=NOW - timedelta(hours=3),
        notes='range feed',
    )
    FeedingSegment.objects.create(
        session=feed,
        side=Event.Side.LEFT,
        started_at=feed.occurred_at,
        ended_at=feed.occurred_at + timedelta(seconds=100),
    )
    FeedingSegment.objects.create(
        session=feed,
        side=Event.Side.RIGHT,
        started_at=feed.occurred_at + timedelta(seconds=100),
        ended_at=feed.occurred_at + timedelta(seconds=150),
    )
    summary = range_summary(events_in_range(baby, '24h', now=NOW))
    assert summary['feeds'] == {
        'total': 1,
        'left': 100,
        'right': 50,
        'duration': 150,
    }
    assert client.get('/trends/').status_code == 302
    login(client, parent)
    assert client.get('/history/?range=24h').status_code == 200
    assert client.post('/history/').status_code == 405
    assert client.get('/trends/').status_code == 200


def test_missing_cursor_floz_volume_large_summary_and_day_error(client, monkeypatch):
    household, baby, parent = _parent(client, username='synth_history_review')
    now = dj_timezone.now()
    first = _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=now - timedelta(minutes=10),
        notes='cursor keep',
    )
    gone = _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=now - timedelta(minutes=20),
        notes='cursor gone',
    )
    older = _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=now - timedelta(minutes=30),
        notes='cursor older',
    )
    gone.delete(actor=parent, expected_version=gone.version)
    page, next_before = slice_history(
        events_in_range(baby, '24h', now=now),
        before_pk=gone.pk,
        limit=1,
        baby=baby,
    )
    assert [row.pk for row in page] == [older.pk]
    kept, _nxt = slice_history(
        events_in_range(baby, '24h', now=now), before_pk=first.pk, limit=1, baby=baby
    )
    assert [row.pk for row in kept] == [older.pk]

    _save(
        parent,
        baby,
        kind=Event.Kind.BOTTLE,
        occurred_at=now - timedelta(minutes=5),
        notes='floz bottle',
        archive={
            'volume_ml': None,
            'volume': {'amount': 2, 'unit': 'floz', 'ml': None},
        },
    )
    summary = range_summary(events_in_range(baby, '24h', now=now))
    assert summary['bottles']['volume_ml'] == pytest.approx(2 * ML_PER_FLOZ)
    monkeypatch.setattr('tracker.summary.SUMMARY_FULL_LIMIT', 0)
    large = summarize_history(events_in_range(baby, '24h', now=now))
    assert large['bottles']['volume_ml'] == pytest.approx(2 * ML_PER_FLOZ)

    day = household.local_date(now).isoformat()
    failed = client.post(
        '/diapers/',
        {
            'diaper_type': 'nope',
            'idempotency_key': 'day-error',
            'day': day,
        },
    )
    assert failed.status_code == 400
    body = failed.content.decode()
    assert 'role="alert"' in body
    assert 'Previous day' in body
    assert 'Last 24 hours' not in body

    ranged = client.post(
        '/diapers/',
        {
            'diaper_type': 'nope',
            'idempotency_key': 'range-error',
            'range': '48h',
            'kind': 'pump',
        },
    )
    ranged_body = ranged.content.decode()
    assert ranged.status_code == 400
    assert 'Last 48 hours' in ranged_body
    assert 'aria-current="page">Pump' in ranged_body
