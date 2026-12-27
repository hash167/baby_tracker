"""Nara-style History tab: 7-day strip, 24h week grid, Filters sheet, and per-day summaries."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from django.conf import settings

from tests.helpers import add_member, login, make_household
from tracker.extra_models import FeedingSegment, Role
from tracker.history_view import anchor_week_end, build_week_grid, parse_history_filters
from tracker.models import Event

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _save(actor, baby, **fields):
    when = fields.pop('occurred_at')
    event = Event(baby=baby, occurred_at=when, **fields)
    event.save(actor=actor)
    return event


def _parent(client, *, username='synth_nara_history', tz='UTC'):
    household, baby, admin = make_household(timezone=tz)
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_week_grid_night_clipping_and_csp_safety(client):
    _household, baby, parent = _parent(client, username='synth_week_grid')
    day_prev = date(2026, 11, 18)
    day_target = date(2026, 11, 19)
    day_next = date(2026, 11, 20)

    # Overnight sleep from 21:15 Nov 18 to 01:00 Nov 19 must split across both columns.
    _save(
        parent,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=datetime(2026, 11, 18, 21, 15, tzinfo=UTC),
        archive={
            'ended_at': datetime(2026, 11, 19, 1, 0, tzinfo=UTC).isoformat(),
        },
        notes='overnight rest',
    )
    # Late-night point diaper at 23:58 Nov 19 must NOT spill into Nov 20.
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        occurred_at=datetime(2026, 11, 19, 23, 58, tzinfo=UTC),
        notes='',
    )

    grid = build_week_grid(
        baby,
        week_end=date(2026, 11, 21),
        categories=[],
        notes_only=False,
        now=datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
    )
    cols = {col['date']: col for col in grid['columns']}
    assert len(cols) == 7
    assert any(b['category'] == 'sleep' for b in cols[day_prev]['blocks'])
    assert any(b['category'] == 'sleep' for b in cols[day_target]['blocks'])
    assert any(b['category'] == 'diaper' for b in cols[day_target]['blocks'])
    assert cols[day_next]['blocks'] == []

    # Future week_end clamps cleanly to today.
    assert anchor_week_end(date(2026, 11, 20), date(2026, 12, 5), None) == date(
        2026, 11, 20
    )

    resp = client.get('/history/?view=week&week=2026-11-21')
    assert resp.status_code == 200
    html = resp.content.decode()
    assert 'id="nara-week-grid"' in html
    assert 'class="week-block week-block-sleep"' in html
    assert 'data-top-pct="' in html
    assert 'data-height-pct="' in html
    assert 'style="' not in html

    partial = client.get('/timeline/partial/?view=week&week=2026-11-21')
    assert partial.status_code == 200
    assert 'week-grid-card' in partial.content.decode()


def test_day_detail_summaries_match_category_math_and_sleep_clipping(client):
    _household, baby, parent = _parent(client, username='synth_day_detail')

    # Sleep: overnight 9:15pm Nov 18 -> 1:00am Nov 19 (1h00m on Nov 19, 3h45m total)
    # plus 3 naps: 3h10m + 3h52m + 3h40m => 11h 42m clipped total sleep on Nov 19.
    _save(
        parent,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=datetime(2026, 11, 18, 21, 15, tzinfo=UTC),
        archive={
            'ended_at': datetime(2026, 11, 19, 1, 0, tzinfo=UTC).isoformat(),
        },
        notes='overnight clip',
    )
    for start_h, start_m, dur_m in (
        (6, 0, 190),
        (11, 0, 232),
        (16, 0, 220),
    ):
        st = datetime(2026, 11, 19, start_h, start_m, tzinfo=UTC)
        _save(
            parent,
            baby,
            kind=Event.Kind.SLEEP,
            occurred_at=st,
            archive={'ended_at': (st + timedelta(minutes=dur_m)).isoformat()},
            notes='',
        )

    # Pump: 27 mL + 56 mL = 83 mL total.
    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 1, 23, tzinfo=UTC),
        archive={'volume_ml': 27, 'duration_seconds': 600},
        notes='morning pump note',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 14, 10, tzinfo=UTC),
        archive={'volume_ml': 56, 'duration_seconds': 900},
        notes='',
    )

    # Feeds: 1 breastfeed (20m left, 10m right => 30m total) + 2 bottles (85 mL breast + 100 mL formula).
    bf = _save(
        parent,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.FINISHED,
        feed_source=Event.FeedSource.TIMER,
        occurred_at=datetime(2026, 11, 19, 7, 15, tzinfo=UTC),
        notes='',
    )
    FeedingSegment.objects.create(
        session=bf,
        side=Event.Side.LEFT,
        started_at=bf.occurred_at,
        ended_at=bf.occurred_at + timedelta(minutes=20),
    )
    FeedingSegment.objects.create(
        session=bf,
        side=Event.Side.RIGHT,
        started_at=bf.occurred_at + timedelta(minutes=20),
        ended_at=bf.occurred_at + timedelta(minutes=30),
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.BOTTLE,
        occurred_at=datetime(2026, 11, 19, 9, 16, tzinfo=UTC),
        archive={'bottle_type': 'breast_milk', 'volume_ml': 85},
        notes='',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.BOTTLE,
        occurred_at=datetime(2026, 11, 19, 13, 0, tzinfo=UTC),
        archive={'bottle_type': 'formula', 'volume_ml': 100},
        notes='formula bottle note',
    )

    # Diapers: 2 wet, 1 dirty, 1 both (Mix) => 4 diapers total: 3 wet, 2 dirty.
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        occurred_at=datetime(2026, 11, 19, 8, 0, tzinfo=UTC),
        notes='',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        occurred_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
        notes='',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.DIRTY,
        occurred_at=datetime(2026, 11, 19, 12, 0, tzinfo=UTC),
        archive={'dirty_color': 'yellow'},
        notes='',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.BOTH,
        occurred_at=datetime(2026, 11, 19, 15, 0, tzinfo=UTC),
        notes='',
    )

    # Sleep-only filtered view matches Nara Sleep day card + overnight row span.
    sleep_page = client.get('/history/?day=2026-11-19&kinds=sleep')
    assert sleep_page.status_code == 200
    sleep_html = sleep_page.content.decode()
    assert '11h 42m total sleep' in sleep_html
    assert '9:15pm–1:00am' in sleep_html
    assert '3h 45m' in sleep_html
    assert 'morning pump note' not in sleep_html
    assert 'class="filter-badge"' in sleep_html
    assert 'aria-current="date"' in sleep_html
    assert 'hx-boost="false" data-open-sleep' in sleep_html
    assert 'style="' not in sleep_html

    # Unfiltered day view shows all categories' summary cards accurately.
    all_page = client.get('/history/?day=2026-11-19')
    assert all_page.status_code == 200
    all_html = all_page.content.decode()
    assert '83 mL total' in all_html
    assert '30m total' in all_html
    assert '20m left' in all_html
    assert '10m right' in all_html
    assert '185 mL total' in all_html
    assert '85 mL breast milk' in all_html
    assert '100 mL formula' in all_html
    assert '3 wet' in all_html
    assert '2 dirty' in all_html
    assert 'Mix' in all_html
    assert 'Yellow' in all_html

    # Empty day and invalid date.
    empty_day = client.get('/history/?day=2026-01-01')
    assert empty_day.status_code == 200
    assert 'Nothing recorded for this day.' in empty_day.content.decode()
    assert client.get('/history/?day=not-a-date').status_code == 404


def test_history_filters_notes_multi_kind_and_household_isolation(client):
    _household, baby, parent = _parent(client, username='synth_filters_nara')
    other_house, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other_house, Role.PARENT, actor=other_admin, username='synth_filters_outsider'
    )

    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 9, 0, tzinfo=UTC),
        archive={'volume_ml': 30},
        notes='pump with note',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
        archive={'volume_ml': 50},
        notes='',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.SLEEP,
        occurred_at=datetime(2026, 11, 19, 11, 0, tzinfo=UTC),
        archive={'ended_at': datetime(2026, 11, 19, 12, 0, tzinfo=UTC).isoformat()},
        notes='sleep with note',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        occurred_at=datetime(2026, 11, 19, 13, 0, tzinfo=UTC),
        notes='diaper with note',
    )
    _save(
        outsider,
        other_baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 9, 30, tzinfo=UTC),
        archive={'volume_ml': 99},
        notes='SecretOtherHouseholdNote',
    )

    cats, notes_only = parse_history_filters(
        {'kinds': ['pump', 'sleep', 'bogus'], 'notes': '1'}
    )
    assert cats == ['pump', 'sleep']
    assert notes_only is True

    filtered = client.get('/history/?day=2026-11-19&kinds=pump&kinds=sleep&notes=1')
    assert filtered.status_code == 200
    body = filtered.content.decode()
    assert 'pump with note' in body
    assert 'sleep with note' in body
    assert 'diaper with note' not in body
    assert '50 mL' not in body
    assert 'SecretOtherHouseholdNote' not in body
    assert '>3<' in body  # 2 categories + notes = 3 active filters badge

    partial = client.get('/timeline/partial/?view=day&day=2026-11-19&notes=1')
    assert partial.status_code == 200
    partial_html = partial.content.decode()
    assert 'pump with note' in partial_html
    assert '50 mL' not in partial_html


def test_default_tab_and_pwa_start_url_open_activity(client):
    assert settings.LOGIN_REDIRECT_URL == '/'
    _household, _baby, _parent_user = _parent(client, username='synth_default_activity')
    home = client.get('/')
    assert home.status_code == 200
    assert 'id="activity-tab"' in home.content.decode()
    manifest = client.get('/manifest.webmanifest')
    assert manifest.status_code == 200
    assert json.loads(manifest.content.decode())['start_url'] == '/'


def test_legacy_path_day_applies_filters_and_keeps_them_on_partial_url(client):
    _household, baby, parent = _parent(client, username='synth_legacy_filters')
    _save(
        parent,
        baby,
        kind=Event.Kind.PUMP,
        occurred_at=datetime(2026, 11, 19, 9, 0, tzinfo=UTC),
        archive={'volume_ml': 30},
        notes='legacy pump note',
    )
    _save(
        parent,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        occurred_at=datetime(2026, 11, 19, 10, 0, tzinfo=UTC),
        notes='legacy diaper note',
    )
    page = client.get('/timeline/2026-11-19/?kind=pump')
    body = page.content.decode()
    assert 'legacy pump note' in body
    assert 'legacy diaper note' not in body
    assert 'data-partial-url="/timeline/partial/?day=2026-11-19&amp;kind=pump"' in body
    partial = client.get('/timeline/partial/?day=2026-11-19&kind=pump')
    assert 'legacy diaper note' not in partial.content.decode()


def test_pump_duration_editor_prefills_seconds():
    js = open('static/js/pump.js', encoding='utf-8').read()
    assert "['total_seconds', '#pump-seconds']" in js
