"""Activity cards, live timers, summary totals, and household isolation."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from tests.helpers import add_member, login, make_household
from tracker.activity import activity_board, ago_label, duration_label, sheet
from tracker.bottles import create_bottle
from tracker.diapers import create_diaper
from tracker.extra_models import Role
from tracker.feed_sheets import press_side
from tracker.feeds import create_manual_feed
from tracker.models import Event
from tracker.pumps import press_pump, save_pump
from tracker.quicklog import create_pump
from tracker.sleeps import save_sleep, start_sleep

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _parent(client, *, timezone='UTC', username='synth_activity_parent'):
    household, baby, admin = make_household(timezone=timezone)
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_ago_label_hours_and_minutes():
    assert ago_label(timedelta(hours=1, minutes=45)) == '1h 45m ago'
    assert ago_label(timedelta(minutes=8)) == '8m ago'
    assert ago_label(timedelta(seconds=-5)) == '0m ago'
    assert ago_label(None) == '—'


def test_activity_board_last_logged_and_running_timers():
    household, baby, actor = make_household(timezone='UTC')
    now = datetime(2026, 6, 15, 20, 0, tzinfo=UTC)
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=now - timedelta(minutes=20),
        notes='',
        idempotency_key='board-diaper',
        now=now,
    )
    create_bottle(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=now - timedelta(minutes=40),
        notes='',
        idempotency_key='board-bottle',
        now=now,
    )
    start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=now - timedelta(minutes=15),
        idempotency_key='board-sleep',
        now=now,
    )
    press_side(
        actor=actor,
        baby=baby,
        side='left',
        idempotency_key='board-feed',
        expected_version=None,
        now=now - timedelta(minutes=5),
    )
    press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='board-pump',
        expected_version=None,
        now=now - timedelta(minutes=3),
    )
    board = activity_board(baby, now=now)
    assert board['diaper']['label'] == 'wet'
    assert '20m ago' in board['diaper']['ago']
    assert board['feed']['active'] is True
    assert board['feed']['running'] is True
    assert board['feed']['started_at']
    assert board['sleep']['active'] is True
    assert board['sleep']['running'] is True
    assert board['pump']['active'] is True
    assert board['pump']['running'] is True
    assert board['feeds']['preview'][0]['kind'] == 'feed'
    assert household.pk == baby.household_id


def test_summary_today_versus_rolling_window_and_units():
    household, baby, actor = make_household(timezone='America/Los_Angeles')
    now = datetime(2026, 6, 15, 20, 0, tzinfo=UTC)
    create_manual_feed(
        actor=actor,
        baby=baby,
        occurred_at=now - timedelta(hours=2),
        left_seconds=600,
        right_seconds=300,
        start_side='left',
        end_side='right',
        notes='',
        idempotency_key='sum-feed',
        now=now,
    )
    create_bottle(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=now - timedelta(hours=1),
        notes='',
        idempotency_key='sum-bottle',
        now=now,
    )
    create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=now - timedelta(hours=30),
        notes='',
        idempotency_key='sum-diaper',
        now=now,
    )
    save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=now - timedelta(hours=3),
        ended_at=now - timedelta(hours=2),
        notes='',
        idempotency_key='sum-sleep',
        now=now,
    )
    other_household, other_baby, other_actor = make_household(timezone='UTC')
    create_bottle(
        actor=other_actor,
        baby=other_baby,
        bottle_type='breast_milk',
        volume='500',
        unit='ml',
        occurred_at=now - timedelta(hours=1),
        notes='other household bottle',
        idempotency_key='sum-other',
        now=now,
    )
    today = sheet(baby, 'today', now=now)
    assert today['breast']['count'] == 1
    assert today['breast']['left'] == '10m'
    assert today['breast']['right'] == '5m'
    assert today['bottle']['count'] == 1
    assert today['bottle']['ml'] == '90 mL'
    assert 'fl oz' in today['bottle']['floz']
    assert today['bottle']['formula_ml'] == '90 mL'
    assert today['diaper']['count'] == 0
    rolling = sheet(baby, '48h', now=now)
    assert rolling['diaper']['wet'] == 1
    assert rolling['diaper']['count'] == 1
    assert rolling['bottle']['count'] == 1
    assert rolling['sleep']['count'] == 1
    assert other_household.pk != household.pk
    other_today = sheet(other_baby, 'today', now=now)
    assert other_today['bottle']['ml'] == '500 mL'
    assert today['bottle']['ml'] != other_today['bottle']['ml']


def test_activity_page_cards_live_timer_and_summary_sheet(client):
    _household, baby, parent = _parent(client)
    now = datetime.now(UTC)
    start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=now - timedelta(minutes=12),
        idempotency_key='page-sleep',
        now=now,
    )
    page = client.get('/')
    assert page.status_code == 200
    body = page.content.decode()
    assert 'id="activity-tab"' in body
    assert 'id="feed-card"' in body
    assert 'Last feeding' in body
    assert 'data-live-timer' in body
    assert 'data-running="1"' in body
    assert 'Add a diaper' in body
    summary = client.get('/activity/summary/?range=24h')
    assert summary.status_code == 200
    text = summary.content.decode()
    assert 'Last 24 hours' in text
    assert 'Breastfeed' in text
    assert 'Bottle feed' in text
    partial = client.get('/activity/partial/')
    assert partial.status_code == 200
    assert b'id="sleep-card"' in partial.content


def test_activity_and_summary_hide_the_other_household(client):
    household, baby, parent = _parent(client, username='synth_activity_home')
    create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='dirty',
        occurred_at=datetime.now(UTC) - timedelta(minutes=5),
        notes='home diaper',
        idempotency_key='home-diaper',
    )
    other_household, other_baby, other_admin = make_household()
    other_parent, _membership = add_member(
        other_household,
        Role.PARENT,
        actor=other_admin,
        username='synth_activity_other',
    )
    create_bottle(
        actor=other_parent,
        baby=other_baby,
        bottle_type='formula',
        volume='240',
        unit='ml',
        occurred_at=datetime.now(UTC) - timedelta(minutes=4),
        notes='foreign bottle note',
        idempotency_key='foreign-bottle',
    )
    create_diaper(
        actor=other_parent,
        baby=other_baby,
        diaper_type='wet',
        occurred_at=datetime.now(UTC) - timedelta(minutes=3),
        notes='foreign diaper note',
        idempotency_key='foreign-diaper',
    )
    page = client.get('/')
    body = page.content.decode()
    assert page.status_code == 200
    assert 'home diaper' in body or 'dirty' in body
    assert 'foreign bottle note' not in body
    assert 'foreign diaper note' not in body
    assert '240 mL' not in body
    summary = client.get('/activity/summary/?range=today')
    text = summary.content.decode()
    assert summary.status_code == 200
    assert '240 mL' not in text
    assert 'foreign bottle note' not in text
    other_board = activity_board(other_baby)
    assert other_board['diaper']['label'] == 'wet'
    home_board = activity_board(baby)
    assert home_board['diaper']['label'] == 'dirty'
    assert Event.objects.filter(household=household).count() >= 1


def test_summary_and_partial_require_login(client):
    assert client.get('/activity/partial/').status_code == 302
    assert client.get('/activity/summary/').status_code == 302


def test_summary_includes_overnight_overlap_and_mixed_bottle_is_labeled_mixed(client):
    household, baby, actor = make_household(timezone='UTC')
    now = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)
    save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=datetime(2026, 6, 14, 22, 0, tzinfo=UTC),
        ended_at=datetime(2026, 6, 15, 6, 0, tzinfo=UTC),
        notes='',
        idempotency_key='overnight-summary-sleep',
        now=now,
    )
    # A feed started before midnight belongs to yesterday's summary, not today's.
    create_manual_feed(
        actor=actor,
        baby=baby,
        occurred_at=datetime(2026, 6, 14, 23, 50, tzinfo=UTC),
        left_seconds=1200,
        right_seconds=0,
        start_side='left',
        end_side='left',
        notes='',
        idempotency_key='overnight-summary-feed',
        now=now,
    )
    create_bottle(
        actor=actor,
        baby=baby,
        bottle_type='mixed',
        volume='120',
        unit='ml',
        occurred_at=datetime(2026, 6, 15, 8, 0, tzinfo=UTC),
        notes='',
        idempotency_key='mixed-bottle-label',
        now=now,
    )
    solids_event = Event(
        baby=baby,
        kind=Event.Kind.SOLIDS,
        occurred_at=datetime(2026, 6, 15, 8, 30, tzinfo=UTC),
        recorded_at=datetime(2026, 6, 15, 8, 30, tzinfo=UTC),
        archive={'foods': 'oatmeal', 'amount': '2 tbsp'},
    )
    solids_event.save(actor=actor)

    today = sheet(baby, 'today', now=now)
    assert today['sleep']['count'] == 1
    assert today['sleep']['duration'] == '6h 0m'
    assert today['breast']['count'] == 0
    assert today['solids']['count'] == 1
    board = activity_board(baby, now=now)
    labels = [row['label'] for row in board['feeds']['all']]
    assert 'Mixed' in labels

    # Paused feed hero must render its elapsed duration even when not running.
    parent, _membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_act_paused'
    )
    login(client, parent)
    real_now = datetime.now(UTC)
    started, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='paused-hero-start',
        expected_version=None,
        now=real_now - timedelta(minutes=4),
    )
    press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='paused-hero-pause',
        expected_version=started.version,
        now=real_now - timedelta(minutes=1),
    )
    partial = client.get('/activity/partial/')
    assert partial.status_code == 200
    body = partial.content.decode()
    assert 'Feeding' in body
    assert '<span>3m</span>' in body

    summary_page = client.get('/activity/summary/?range=24h')
    assert summary_page.status_code == 200
    assert b'Solids' in summary_page.content


def test_activity_rows_open_edit_sheets_without_htmx_boost(client):
    """Saved Activity rows must not inherit body hx-boost.

    Each row is an <a href="/history/"> fallback. The sheet scripts call
    preventDefault, but HTMX boost handles the click on the anchor first and
    would otherwise navigate to History instead of opening the editor.
    """
    _household, baby, parent = _parent(client, username='synth_activity_boost')
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for index in range(4):
        stamp = now - timedelta(minutes=10 + index)
        # Activity cards list the current local day. Just after midnight,
        # keep the four rows of each kind on today and not in the future.
        if stamp < day_start:
            stamp = min(now, day_start + timedelta(minutes=index + 1))
        save_sleep(
            actor=parent,
            baby=baby,
            occurred_at=stamp - timedelta(minutes=30),
            ended_at=stamp,
            notes='',
            idempotency_key=f'boost-sleep-{index}',
            now=now,
        )
        create_bottle(
            actor=parent,
            baby=baby,
            bottle_type='formula',
            volume='60',
            unit='ml',
            occurred_at=stamp,
            notes='',
            idempotency_key=f'boost-bottle-{index}',
        )
        create_diaper(
            actor=parent,
            baby=baby,
            diaper_type='wet',
            occurred_at=stamp,
            notes='',
            idempotency_key=f'boost-diaper-{index}',
        )
        save_pump(
            actor=parent,
            baby=baby,
            occurred_at=stamp,
            mode='total',
            notes='',
            left_ml='',
            right_ml='',
            total_ml='40',
            total_seconds=300,
            idempotency_key=f'boost-pump-{index}',
            now=now,
        )

    page = client.get('/')
    assert page.status_code == 200
    body = page.content.decode()
    assert 'hx-boost="true"' in body
    rows = re.findall(r'<a\b[^>]*class="act-line"[^>]*>', body)
    assert len(rows) >= 16
    for tag in rows:
        assert 'href="/history/"' in tag
        assert 'hx-boost="false"' in tag
        assert (
            'data-open-sleep' in tag
            or 'data-open-feed' in tag
            or 'data-open-pump' in tag
            or 'data-open-diaper' in tag
        )

    partial = client.get('/activity/partial/')
    assert partial.status_code == 200
    partial_rows = re.findall(
        r'<a\b[^>]*class="act-line"[^>]*>', partial.content.decode()
    )
    assert partial_rows
    for tag in partial_rows:
        assert 'hx-boost="false"' in tag


def test_activity_earlier_entries_links_filter_history_by_card(client):
    _parent(client, username='synth_activity_earlier')
    page = client.get('/')
    assert page.status_code == 200
    body = page.content.decode()
    expected = {
        'feed-card': '/history/?kind=feed',
        'pump-card': '/history/?kind=pump',
        'diaper-card': '/history/?kind=diaper',
        'sleep-card': '/history/?kind=sleep',
    }
    for card_id, href in expected.items():
        card = re.search(
            rf'<article[^>]*id="{card_id}"[\s\S]*?</article>',
            body,
        )
        assert card is not None
        assert f'href="{href}">Earlier entries ›</a>' in card.group(0)
        history = client.get(href)
        assert history.status_code == 200
        text = history.content.decode()
        label = card_id.split('-', 1)[0].capitalize()
        assert f'aria-current="page">{label}' in text

    partial = client.get('/activity/partial/')
    assert partial.status_code == 200
    partial_body = partial.content.decode()
    for href in expected.values():
        assert f'href="{href}">Earlier entries ›</a>' in partial_body


def test_duration_label_hours_and_minutes():
    assert duration_label(0) == '0m'
    assert duration_label(55 * 60) == '55m'
    assert duration_label(16 * 3600 + 43 * 60) == '16h 43m'
    assert duration_label(6 * 3600) == '6h 0m'


def test_summary_sheet_sleep_duration_and_subtitles_omit_duplicate_counts(client):
    _household, baby, parent = _parent(client, username='synth_summary_format')
    now = datetime.now(UTC)
    empty = client.get('/activity/summary/?range=24h')
    empty_text = empty.content.decode()
    assert empty.status_code == 200
    assert '0m · L 0m · R 0m' in empty_text
    assert '0 · 0m · L 0m · R 0m' not in empty_text
    assert '0 meals' not in empty_text
    assert '>meals</p>' in empty_text
    assert '0m' in empty_text
    assert '0.0 h' not in empty_text
    assert ' h</p>' not in empty_text

    create_manual_feed(
        actor=parent,
        baby=baby,
        occurred_at=now - timedelta(hours=2),
        left_seconds=600,
        right_seconds=300,
        start_side='left',
        end_side='right',
        notes='',
        idempotency_key='fmt-feed',
        now=now,
    )
    create_bottle(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=now - timedelta(hours=1),
        notes='',
        idempotency_key='fmt-bottle',
        now=now,
    )
    solids_event = Event(
        baby=baby,
        kind=Event.Kind.SOLIDS,
        occurred_at=now - timedelta(minutes=50),
        recorded_at=now - timedelta(minutes=50),
        archive={'foods': 'oatmeal', 'amount': '2 tbsp'},
    )
    solids_event.save(actor=parent)
    create_pump(
        actor=parent,
        baby=baby,
        volume='60',
        occurred_at=now - timedelta(minutes=45),
        idempotency_key='fmt-pump',
        now=now,
    )
    create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='wet',
        occurred_at=now - timedelta(minutes=40),
        notes='',
        idempotency_key='fmt-diaper',
        now=now,
    )
    save_sleep(
        actor=parent,
        baby=baby,
        occurred_at=now - timedelta(hours=16, minutes=43),
        ended_at=now,
        notes='',
        idempotency_key='fmt-sleep',
        now=now,
    )
    totals = sheet(baby, '24h', now=now)
    assert totals['sleep']['count'] == 1
    assert totals['sleep']['duration'] == '16h 43m'
    assert 'hours' not in totals['sleep']

    page = client.get('/activity/summary/?range=24h')
    text = page.content.decode()
    assert page.status_code == 200
    assert '15m · L 10m · R 5m' in text
    assert '1 · 15m · L 10m · R 5m' not in text
    assert '3 fl oz · 90 mL' in text
    assert '1 · 3 fl oz' not in text
    assert '>meal</p>' in text
    assert '1 meal' not in text
    assert '60 mL' in text
    assert '1 · 60 mL' not in text
    assert '1 wet · 0 dirty · 0 mix · 0 dry' in text
    assert '16h 43m' in text
    assert '1 · 16h 43m' not in text
    assert '16.7 h' not in text
    assert ' h</p>' not in text
