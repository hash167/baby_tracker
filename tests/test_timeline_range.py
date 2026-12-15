"""Rolling timeline ranges. Synthetic instants only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.helpers import add_member, login, make_household
from tracker.extra_models import FeedingSegment, Role
from tracker.models import Event
from tracker.summary import events_in_range, range_bounds, range_summary

pytestmark = pytest.mark.django_db
UTC = timezone.utc
NOW = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)


def _save(actor, baby, **fields):
    when = fields.pop('occurred_at')
    event = Event(
        household=baby.household,
        baby=baby,
        occurred_at=when,
        recorded_at=when,
        **fields,
    )
    event.save(actor=actor)
    return event


def test_bounds_use_the_household_zone_and_a_rolling_duration():
    household, _baby, _actor = make_household(timezone='America/Los_Angeles')
    start, end = range_bounds(household, '24h', now=NOW)
    assert end == NOW
    assert start == NOW - timedelta(hours=24)
    week_start, week_end = range_bounds(household, '7d', now=NOW)
    assert week_end == NOW
    assert week_start == NOW - timedelta(days=7)


def test_range_counts_boundaries_imports_and_one_feed_once():
    _household, baby, actor = make_household(timezone='America/Los_Angeles')
    for diaper_type, shift in (
        ('wet', timedelta(hours=1)),
        ('dirty', timedelta(hours=23)),
        ('both', timedelta(hours=30)),
        ('dry', timedelta(days=6)),
    ):
        _save(
            actor,
            baby,
            kind=Event.Kind.DIAPER,
            diaper_type=diaper_type,
            occurred_at=NOW - shift,
            notes='',
        )
    _save(
        actor,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=NOW - timedelta(hours=24),
        source_system='nara',
        source_activity_id='act-range-wet',
        notes='imported wet',
    )
    _save(
        actor,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=NOW - timedelta(hours=2),
        source_system='nara',
        source_activity_id='act-range-sleep',
        notes='',
    )
    feed = _save(
        actor,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.FINISHED,
        feed_source=Event.FeedSource.TIMER,
        occurred_at=NOW - timedelta(hours=3),
        notes='',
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
        started_at=feed.occurred_at,
        ended_at=feed.occurred_at + timedelta(seconds=50),
    )
    _save(
        actor,
        baby,
        kind=Event.Kind.GROWTH,
        occurred_at=NOW - timedelta(days=3),
        notes='',
    )
    outside = _save(
        actor,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=NOW - timedelta(hours=24, microseconds=1),
        notes='just outside 24h',
    )
    _save(
        actor,
        baby,
        kind=Event.Kind.MEDICAL,
        occurred_at=NOW - timedelta(days=7, seconds=1),
        notes='outside the week',
    )
    future = _save(
        actor,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=NOW + timedelta(seconds=1),
        notes='after now',
    )
    removed = _save(
        actor,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=NOW - timedelta(minutes=5),
        notes='deleted',
    )
    removed.delete(actor=actor, expected_version=removed.version)

    day = list(events_in_range(baby, '24h', now=NOW))
    summary = range_summary(day)
    assert summary['diapers'] == {
        'total': 3,
        'wet': 2,
        'dirty': 1,
        'both': 0,
        'dry': 0,
    }
    assert summary['feeds'] == {
        'total': 1,
        'left': 100,
        'right': 50,
        'duration': 150,
    }
    other = {item['kind']: item['count'] for item in summary['other']}
    assert other['sleep'] == 1
    assert other['growth'] == 0
    assert len(day) == len({event.pk for event in day})
    assert outside.pk not in {event.pk for event in day}
    assert future.pk not in {event.pk for event in day}
    assert removed.pk not in {event.pk for event in day}

    two_days = range_summary(events_in_range(baby, '48h', now=NOW))
    assert two_days['diapers']['total'] == 5
    assert two_days['diapers']['both'] == 1
    assert two_days['diapers']['dirty'] == 2
    assert outside.pk in {event.pk for event in events_in_range(baby, '48h', now=NOW)}

    week = range_summary(events_in_range(baby, '7d', now=NOW))
    assert week['diapers'] == {
        'total': 6,
        'wet': 2,
        'dirty': 2,
        'both': 1,
        'dry': 1,
    }
    week_other = {item['kind']: item['count'] for item in week['other']}
    assert week_other['growth'] == 1
    assert week_other['sleep'] == 1
    week_ids = {event.pk for event in events_in_range(baby, '7d', now=NOW)}
    assert future.pk not in week_ids
    edge = _save(
        actor,
        baby,
        kind=Event.Kind.UNKNOWN,
        occurred_at=NOW - timedelta(days=7),
        notes='',
    )
    week_edge = range_summary(events_in_range(baby, '7d', now=NOW))
    assert {item['kind']: item['count'] for item in week_edge['other']}['unknown'] == 1
    assert edge.pk in {event.pk for event in events_in_range(baby, '7d', now=NOW)}


def test_another_household_is_not_counted():
    _household, baby, actor = make_household(timezone='UTC')
    other_household, other_baby, other_actor = make_household(timezone='UTC')
    _save(
        actor,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=NOW - timedelta(hours=1),
        notes='home wet',
    )
    _save(
        other_actor,
        other_baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=NOW - timedelta(hours=1),
        notes='OtherHouseNoteQq',
    )
    rows = list(events_in_range(baby, '24h', now=NOW))
    summary = range_summary(rows)
    assert summary['diapers']['total'] == 1
    assert summary['diapers']['wet'] == 1
    assert summary['diapers']['dirty'] == 0
    assert all(event.household_id == baby.household_id for event in rows)
    assert other_household.pk != baby.household_id


def test_timeline_page_defaults_to_24h_and_partial_switches(client):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_range_parent'
    )
    login(client, parent)
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=datetime.now(UTC) - timedelta(hours=1),
        notes='range wet',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dry',
        occurred_at=datetime.now(UTC) - timedelta(hours=30),
        notes='range dry',
    )
    page = client.get('/timeline/')
    assert page.status_code == 200
    body = page.content.decode()
    assert 'Last 24 hours' in body
    assert 'aria-current="page"' in body
    assert 'range wet' in body
    assert 'range dry' not in body
    assert 'id="diaper-total">1<' in body

    wider = client.get('/timeline/partial/?range=48h')
    assert wider.status_code == 200
    wider_body = wider.content.decode()
    assert 'Last 48 hours' in wider_body
    assert 'range wet' in wider_body
    assert 'range dry' in wider_body
    assert 'id="diaper-total">2<' in wider_body

    missing = client.get('/timeline/?range=nope')
    assert 'Last 24 hours' in missing.content.decode()


def test_thirty_days_all_time_and_unknown_ranges(client, monkeypatch):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_long_range'
    )
    login(client, parent)
    now = datetime.now(UTC)
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type='wet',
        occurred_at=now - timedelta(hours=1),
        notes='recent thirty',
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
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=now - timedelta(days=31),
        notes='outside thirty',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=datetime(2019, 1, 2, tzinfo=UTC),
        notes='ancient row',
    )
    start, end = range_bounds(household, '30d', now=NOW)
    assert end == NOW
    assert start == NOW - timedelta(days=30)
    all_start, all_end = range_bounds(household, 'all', now=NOW)
    assert all_start == datetime(1970, 1, 1, tzinfo=UTC)
    assert all_end == NOW
    with pytest.raises(ValueError):
        range_bounds(household, '14d', now=NOW)

    month = client.get('/timeline/?range=30d').content.decode()
    assert 'Last 30 days' in month
    assert 'recent thirty' in month
    assert 'month pump' in month
    assert 'outside thirty' not in month
    assert 'ancient row' not in month
    assert 'aria-current="page">All' in month
    assert 'Load more' not in month

    pumped = client.get('/timeline/?range=30d&kind=pump').content.decode()
    assert 'month pump' in pumped
    assert 'recent thirty' not in pumped
    assert 'range=30d&amp;kind=pump' in pumped
    assert 'aria-current="page">Pump' in pumped

    everything = client.get('/timeline/?range=all&kind=sleep').content.decode()
    assert 'All time' in everything
    assert 'ancient row' in everything
    assert 'month pump' not in everything
    assert 'range=all&amp;kind=sleep' in everything

    fallback = client.get('/timeline/?range=14d').content.decode()
    assert 'Last 24 hours' in fallback
    assert '30 days' in fallback
    assert '14 days' not in fallback

    for key in ('30d', 'all', '14d'):
        summary = client.get(f'/activity/summary/?range={key}')
        assert summary.status_code == 200

    monkeypatch.setattr('tracker.views.HISTORY_PAGE_SIZE', 1)
    first = client.get('/timeline/?range=all')
    first_body = first.content.decode()
    assert 'Load more' in first_body
    assert 'recent thirty' in first_body
    assert 'ancient row' not in first_body
    marker = 'before='
    start_at = first_body.index(marker) + len(marker)
    before = first_body[start_at : first_body.index('&amp;more=1', start_at)]
    older = client.get(f'/timeline/partial/?range=all&before={before}&more=1')
    assert older.status_code == 200
    older_body = older.content.decode()
    assert 'recent thirty' not in older_body
    assert 'month pump' in older_body or 'outside thirty' in older_body
    junk = client.get('/timeline/?range=all&before=not-a-uuid')
    assert junk.status_code == 200
    assert 'recent thirty' in junk.content.decode()
