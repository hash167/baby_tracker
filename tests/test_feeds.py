"""Breastfeed L/R timer start/switch/pause/stop/save and household isolation."""

from datetime import datetime, timedelta, timezone

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.exceptions import VersionConflict
from tracker.extra_models import FeedingSegment, Role
from tracker.feed_sheets import press_side, save_breast
from tracker.feeds import apply_timer, display_totals, open_feed
from tracker.models import Event

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _parent(client, *, username='synth_feed_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def _start(actor, baby, when, side='left', key='start-1'):
    return apply_timer(
        actor=actor,
        baby=baby,
        action='start',
        side=side,
        idempotency_key=key,
        expected_version=None,
        now=when,
    )


def test_start_switch_pause_stop_and_segment_persistence():
    _household, baby, actor = make_household()
    start = datetime(2026, 6, 15, 12, tzinfo=UTC)
    session, replay = _start(actor, baby, start)
    assert replay is False
    assert session.feed_state == Event.FeedState.ACTIVE
    assert session.start_side == Event.Side.LEFT
    assert FeedingSegment.objects.filter(session=session).count() == 1
    switched, _replay = apply_timer(
        actor=actor,
        baby=baby,
        action='switch',
        side='',
        idempotency_key='seq-switch',
        expected_version=session.version,
        now=start + timedelta(seconds=30),
    )
    segments = list(switched.segments.order_by('started_at'))
    assert len(segments) == 2
    assert segments[0].ended_at == segments[1].started_at
    assert segments[0].side == Event.Side.LEFT
    assert segments[1].side == Event.Side.RIGHT
    paused, _replay = apply_timer(
        actor=actor,
        baby=baby,
        action='pause',
        side='',
        idempotency_key='seq-pause',
        expected_version=switched.version,
        now=start + timedelta(seconds=50),
    )
    assert paused.feed_state == Event.FeedState.PAUSED
    assert paused.segments.filter(ended_at__isnull=True).count() == 0
    with pytest.raises(VersionConflict):
        apply_timer(
            actor=actor,
            baby=baby,
            action='finish',
            side='',
            idempotency_key='seq-stale',
            expected_version=1,
            now=start + timedelta(seconds=50),
        )
    finished, _replay = apply_timer(
        actor=actor,
        baby=baby,
        action='finish',
        side='',
        idempotency_key='seq-finish',
        expected_version=paused.version,
        now=start + timedelta(seconds=50),
    )
    left, right = display_totals(finished)
    assert (left, right) == (30, 20)
    assert finished.feed_state == Event.FeedState.FINISHED
    assert open_feed(baby) is None
    assert FeedingSegment.objects.filter(session=finished).count() == 2
    assert finished.history().filter(action='create').get().actor_id == actor.pk


def test_press_side_and_save_breast_keep_one_open_feed():
    _household, baby, actor = make_household()
    start = dj_timezone.now() - timedelta(minutes=5)
    left, _replay = press_side(
        actor=actor,
        baby=baby,
        side='left',
        idempotency_key='side-left',
        expected_version=None,
        now=start,
    )
    switched, _replay = press_side(
        actor=actor,
        baby=baby,
        side='right',
        idempotency_key='side-right',
        expected_version=left.version,
        now=start + timedelta(minutes=2),
    )
    assert switched.end_side == Event.Side.RIGHT
    paused, _replay = press_side(
        actor=actor,
        baby=baby,
        side='right',
        idempotency_key='side-pause',
        expected_version=switched.version,
        now=start + timedelta(minutes=3),
    )
    assert paused.feed_state == Event.FeedState.PAUSED
    saved, _replay = save_breast(
        actor=actor,
        baby=baby,
        occurred_at=start,
        left_seconds=None,
        right_seconds=None,
        notes='timer feed',
        idempotency_key='side-save',
        now=start + timedelta(minutes=3),
    )
    assert saved.feed_state == Event.FeedState.FINISHED
    assert saved.notes == 'timer feed'
    assert open_feed(baby) is None
    again, replay = _start(
        actor, baby, start + timedelta(minutes=10), side='right', key='start-2'
    )
    assert again.pk != saved.pk
    second, replay_start = _start(
        actor, baby, start + timedelta(minutes=11), side='left', key='start-3'
    )
    assert second.pk == again.pk
    assert replay_start is False
    duplicate = Event(
        baby=baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.ACTIVE,
        feed_source=Event.FeedSource.TIMER,
        occurred_at=start,
        recorded_at=start,
    )
    with pytest.raises(ValidationError):
        duplicate.save(actor=actor)


def test_breastfeed_sheet_routes_audit_actor_and_cross_household(client):
    _household, baby, parent = _parent(client)
    sheet = client.get('/feeds/sheet/')
    assert sheet.status_code == 200
    body = sheet.content.decode()
    assert 'Start Left' in body and 'Start Right' in body
    started = client.post(
        '/feeds/',
        {
            'action': 'start',
            'side': 'left',
            'idempotency_key': 'http-start',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started.status_code == 200
    assert b'Pause' in started.content
    event = open_feed(baby)
    assert event.history().get().actor_id == parent.pk
    assert FeedingSegment.objects.filter(session=event, side='left').count() == 1
    switched = client.post(
        '/feeds/',
        {
            'action': 'start',
            'side': 'right',
            'version': event.version,
            'idempotency_key': 'http-switch',
        },
        HTTP_HX_REQUEST='true',
    )
    assert switched.status_code == 200
    event.refresh_from_db()
    assert event.end_side == Event.Side.RIGHT
    paused = client.post(
        '/feeds/',
        {
            'action': 'pause',
            'side': 'right',
            'version': event.version,
            'idempotency_key': 'http-pause',
        },
        HTTP_HX_REQUEST='true',
    )
    assert paused.status_code == 200
    event.refresh_from_db()
    assert event.feed_state == Event.FeedState.PAUSED
    saved = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': event.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'http feed',
            'idempotency_key': 'http-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    assert 'Saved Breastfeed' in saved.content.decode()
    event.refresh_from_db()
    assert event.notes == 'http feed'
    assert event.feed_state == Event.FeedState.FINISHED
    assert event.history().filter(action='update').exists()
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _membership = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_feed_outsider'
    )
    foreign, _replay = press_side(
        actor=outsider,
        baby=other_baby,
        side='left',
        idempotency_key='foreign-feed',
        expected_version=None,
    )
    login(client, parent)
    assert client.get(f'/feeds/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'occurred_at': foreign.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'stolen',
            'idempotency_key': 'steal-feed',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 400
    foreign.refresh_from_db()
    assert foreign.feed_state == Event.FeedState.ACTIVE
    assert foreign.notes == ''
    activity = client.get('/')
    assert b'data-open-feed' in activity.content
