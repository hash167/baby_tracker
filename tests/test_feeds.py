"""Breastfeed L/R timer start/switch/pause/stop/save and household isolation."""

import re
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
        expected_version=paused.version,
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
    sheet = client.get('/feeds/sheet/?kind=breast')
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
    running_save = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': event.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'still running',
            'idempotency_key': 'http-keep-running',
        },
        HTTP_HX_REQUEST='true',
    )
    assert running_save.status_code == 200
    running_body = running_save.content.decode()
    assert 'Pause' in running_body
    assert 'readonly' in running_body
    assert 'close-feed' not in (running_save.get('HX-Trigger') or '')
    event.refresh_from_db()
    assert event.notes == 'still running'
    assert event.feed_state == Event.FeedState.ACTIVE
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


def test_feed_atomicity_concurrency_running_edit_error_echo_and_bounds(client):
    _household, baby, parent = _parent(client)
    start = dj_timezone.now() - timedelta(minutes=10)

    # Stale press_side with expected_version=None while a session is open conflicts.
    active, _replay = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='active-1',
        expected_version=None,
        now=start,
    )
    with pytest.raises(VersionConflict):
        press_side(
            actor=parent,
            baby=baby,
            side='right',
            idempotency_key='stale-start',
            expected_version=None,
            now=start + timedelta(minutes=1),
        )

    # Editing side durations while the timer is running is rejected.
    with pytest.raises(ValidationError, match='Pause the timer'):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=start,
            left_seconds=120,
            right_seconds=60,
            notes='edited while running',
            idempotency_key='running-clock-edit',
            expected_version=active.version,
            now=start + timedelta(minutes=2),
        )

    # Paused feed finish is atomic: invalid 0/0 totals leave it PAUSED with no key consumed.
    paused, _replay = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='pause-1',
        expected_version=active.version,
        now=start + timedelta(minutes=2),
    )
    with pytest.raises(ValidationError, match='longer than zero'):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=start,
            left_seconds=0,
            right_seconds=0,
            notes='must not lose',
            idempotency_key='atomic-finish-key',
            expected_version=paused.version,
            now=start + timedelta(minutes=3),
        )
    paused.refresh_from_db()
    assert paused.feed_state == Event.FeedState.PAUSED
    assert paused.notes == ''

    # Retrying with the SAME key and valid totals finishes atomically in one save.
    finished, replay = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=start,
        left_seconds=180,
        right_seconds=60,
        notes='kept note',
        idempotency_key='atomic-finish-key',
        expected_version=paused.version,
        now=start + timedelta(minutes=3),
    )
    assert replay is False
    assert finished.feed_state == Event.FeedState.FINISHED
    assert finished.notes == 'kept note'
    assert finished.left_seconds == 180 and finished.right_seconds == 60
    assert finished.feed_ended_at == start + timedelta(seconds=240)
    assert finished.history().filter(action='update').count() == 2  # pause + finish

    # Existing-feed edit is atomic (1 update row) and replays on duplicate key.
    edited, replay = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=start,
        left_seconds=240,
        right_seconds=120,
        notes='updated note',
        idempotency_key='edit-existing-1',
        event_id=finished.pk,
        expected_version=finished.version,
        now=start + timedelta(minutes=4),
    )
    assert replay is False
    assert edited.feed_ended_at == start + timedelta(seconds=360)
    assert edited.history().filter(action='update').count() == 3
    replayed, replay = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=start,
        left_seconds=240,
        right_seconds=120,
        notes='updated note',
        idempotency_key='edit-existing-1',
        event_id=finished.pk,
        expected_version=finished.version,
        now=start + timedelta(minutes=4),
    )
    assert replay is True and replayed.pk == edited.pk
    assert replayed.history().filter(action='update').count() == 3

    # HTTP error re-renders keep target event_id and echo submitted values.
    conflict = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(edited.pk),
            'version': edited.version + 99,
            'clock_edited': '1',
            'left_minutes': '5',
            'left_seconds': '30',
            'right_minutes': '2',
            'right_seconds': '0',
            'notes': 'echoed draft',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'echo-conflict',
        },
        HTTP_HX_REQUEST='true',
    )
    assert conflict.status_code == 409
    body = conflict.content.decode()
    assert f'name="event_id" value="{edited.pk}"' in body
    assert 'echoed draft' in body
    assert 'data-minutes="left" value="5"' in body
    assert 'data-clock-edited="1"' in body

    # Non-finite and excessive clock numbers return 400 (never 500 OverflowError).
    for bad_minutes in ('inf', 'nan', '1e309', '2000', '-1'):
        res = client.post(
            '/feeds/',
            {
                'action': 'save',
                'event_id': str(edited.pk),
                'version': edited.version,
                'clock_edited': '1',
                'left_minutes': bad_minutes,
                'left_seconds': '0',
                'right_minutes': '0',
                'right_seconds': '0',
                'notes': 'bad number',
                'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
                'idempotency_key': f'bad-num-{bad_minutes}',
            },
            HTTP_HX_REQUEST='true',
        )
        assert res.status_code == 400
        assert f'name="event_id" value="{edited.pk}"' in res.content.decode()

    # Each form in the breastfeed sheet has its own idempotency key.
    sheet_html = client.get('/feeds/sheet/?kind=breast').content.decode()
    keys = re.findall(r'name="idempotency_key" value="([^"]+)"', sheet_html)
    assert len(keys) == 3 and len(set(keys)) == 3

    # Stale Pause with no open feed conflicts instead of starting a new feed.
    stale_pause = client.post(
        '/feeds/',
        {
            'action': 'pause',
            'side': 'left',
            'version': '1',
            'idempotency_key': 'stale-pause-none',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stale_pause.status_code == 409
    assert open_feed(baby) is None

    # Untyped finish keeps first segment start and real end time across a pause gap.
    gap_start = dj_timezone.now() - timedelta(minutes=15)
    seg_active, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='gap-start',
        expected_version=None,
        now=gap_start,
    )
    seg_paused, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='gap-pause',
        expected_version=seg_active.version,
        now=gap_start + timedelta(minutes=2),
    )
    finish_now = gap_start + timedelta(minutes=10)
    gap_done, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=gap_start.replace(second=0, microsecond=0),
        left_seconds=None,
        right_seconds=None,
        notes='gap preserved',
        idempotency_key='gap-finish',
        expected_version=seg_paused.version,
        now=finish_now,
    )
    assert gap_done.occurred_at == gap_start
    assert gap_done.feed_ended_at == finish_now
    assert gap_done.left_seconds == 120 and gap_done.right_seconds == 0

    # Notes-only edit on a finished timer feed keeps occurred_at and pause-gap end time.
    notes_only, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=gap_start.replace(second=0, microsecond=0),
        left_seconds=None,
        right_seconds=None,
        notes='only notes changed',
        idempotency_key='notes-only-gap',
        event_id=gap_done.pk,
        expected_version=gap_done.version,
        now=finish_now,
    )
    assert notes_only.occurred_at == gap_start
    assert notes_only.feed_ended_at == finish_now
    assert notes_only.notes == 'only notes changed'
    assert notes_only.totals_overridden is False

    # User-picked start time on untyped finish is honored.
    pick_start = dj_timezone.now() - timedelta(minutes=25)
    p_act, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='pick-start',
        expected_version=None,
        now=pick_start,
    )
    p_pause, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='pick-pause',
        expected_version=p_act.version,
        now=pick_start + timedelta(minutes=2),
    )
    picked_when = (pick_start - timedelta(minutes=5)).replace(second=0, microsecond=0)
    picked_done, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=picked_when,
        left_seconds=None,
        right_seconds=None,
        notes='picked start',
        idempotency_key='pick-finish',
        expected_version=p_pause.version,
        now=pick_start + timedelta(minutes=6),
    )
    assert picked_done.occurred_at == picked_when

    # Non-HTMX start redirects to /history/.
    plain_start = client.post(
        '/feeds/',
        {'action': 'start', 'side': 'right', 'idempotency_key': 'plain-start'},
    )
    assert plain_start.status_code == 302 and plain_start['Location'] == '/history/'


@pytest.mark.django_db
def test_breast_review_round_fixes(client):
    _household, baby, parent = _parent(client, username='synth_feed_review')

    start = (dj_timezone.now() - timedelta(minutes=10)).replace(
        second=37, microsecond=0
    )
    active, _r = press_side(
        actor=parent,
        baby=baby,
        side='right',
        idempotency_key='r-start',
        expected_version=None,
        now=start,
    )

    # Missing expected_version on an active open feed must raise VersionConflict.
    with pytest.raises(VersionConflict):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=start.replace(second=0),
            left_seconds=None,
            right_seconds=None,
            notes='should not overwrite',
            idempotency_key='r-active-no-ver',
            expected_version=None,
            now=start + timedelta(minutes=1),
        )

    # Saving while running keeps seconds when the minute is unchanged.
    kept, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=start.replace(second=0),
        left_seconds=None,
        right_seconds=None,
        notes='keep seconds',
        idempotency_key='r-keep-sec',
        expected_version=active.version,
        now=start + timedelta(minutes=1),
    )
    assert kept.occurred_at == start

    # Moving start time past the first segment while running is rejected.
    with pytest.raises(ValidationError):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=(start + timedelta(minutes=2)).replace(second=0),
            left_seconds=None,
            right_seconds=None,
            notes='too late',
            idempotency_key='r-late-start',
            expected_version=kept.version,
            now=start + timedelta(minutes=3),
        )

    # apply_timer finish on a 0/0 session records at least 1s on the last side.
    zero_done, _r = apply_timer(
        actor=parent,
        baby=baby,
        action='finish',
        side='',
        idempotency_key='r-zero-finish',
        expected_version=kept.version,
        now=start,
    )
    assert zero_done.left_seconds == 0 and zero_done.right_seconds == 1

    # Missing expected_version on a paused open feed must raise VersionConflict.
    p_start = (dj_timezone.now() - timedelta(minutes=5)).replace(microsecond=0)
    p_act, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='r-p-start',
        expected_version=None,
        now=p_start,
    )
    paused, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='r-p-pause',
        expected_version=p_act.version,
        now=p_start,
    )
    with pytest.raises(VersionConflict):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=p_start.replace(second=0),
            left_seconds=60,
            right_seconds=0,
            notes='should not steal',
            idempotency_key='r-paused-no-ver',
            expected_version=None,
            now=p_start + timedelta(seconds=10),
        )
    # Finish cleanly for subsequent tests.
    apply_timer(
        actor=parent,
        baby=baby,
        action='finish',
        side='',
        idempotency_key='r-p-done',
        expected_version=paused.version,
        now=p_start,
    )

    # Notes-only edit on a finished feed with null/0/0 durations succeeds.
    null_feed = Event(
        baby=baby,
        kind=Event.Kind.FEED,
        feed_source=Event.FeedSource.MANUAL,
        feed_state=Event.FeedState.FINISHED,
        occurred_at=start - timedelta(hours=1),
        feed_ended_at=start - timedelta(hours=1),
        left_seconds=None,
        right_seconds=None,
        notes='old',
    )
    null_feed.save(actor=parent)
    edited_null, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=null_feed.occurred_at.replace(second=0, microsecond=0),
        left_seconds=None,
        right_seconds=None,
        notes='updated note',
        idempotency_key='r-null-notes',
        event_id=null_feed.pk,
        expected_version=null_feed.version,
        now=dj_timezone.now(),
    )
    assert edited_null.notes == 'updated note'
    assert edited_null.left_seconds is None and edited_null.right_seconds is None

    # Moving only start time on a feed with null durations succeeds and shifts end.
    shifted_start = (edited_null.occurred_at - timedelta(minutes=10)).replace(
        second=0, microsecond=0
    )
    shifted_null, _r = save_breast(
        actor=parent,
        baby=baby,
        occurred_at=shifted_start,
        left_seconds=None,
        right_seconds=None,
        notes='shifted note',
        idempotency_key='r-null-shift',
        event_id=edited_null.pk,
        expected_version=edited_null.version,
        now=dj_timezone.now(),
    )
    assert shifted_null.occurred_at == shifted_start
    assert shifted_null.feed_ended_at == edited_null.feed_ended_at + (
        shifted_start - edited_null.occurred_at
    )
    assert shifted_null.left_seconds is None and shifted_null.right_seconds is None
    assert shifted_null.totals_overridden is False
    edited_null = shifted_null

    # Soft-deleted feed edit returns 409 instead of 500.
    deleted_ver = edited_null.version
    edited_null.delete(actor=parent, expected_version=edited_null.version)
    res = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(edited_null.pk),
            'version': str(deleted_ver),
            'occurred_at': edited_null.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'after delete',
            'idempotency_key': 'r-edit-deleted',
        },
        HTTP_HX_REQUEST='true',
    )
    assert res.status_code == 409
    assert 'deleted' in res.content.decode().lower()

    # Editing an existing breastfeed without a version fails with 409.
    existing = Event(
        baby=baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.FINISHED,
        feed_source=Event.FeedSource.MANUAL,
        occurred_at=start - timedelta(hours=2),
        feed_ended_at=start - timedelta(hours=2) + timedelta(minutes=5),
        left_seconds=300,
        right_seconds=0,
        notes='before',
    )
    existing.save(actor=parent)
    with pytest.raises(VersionConflict):
        save_breast(
            actor=parent,
            baby=baby,
            occurred_at=existing.occurred_at,
            left_seconds=None,
            right_seconds=None,
            notes='overwrite without version',
            idempotency_key='r-edit-missing-ver',
            event_id=existing.pk,
            expected_version=None,
            now=dj_timezone.now(),
        )
    res = client.post(
        '/feeds/',
        {
            'action': 'save',
            'event_id': str(existing.pk),
            'occurred_at': existing.occurred_at.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'overwrite without version',
            'idempotency_key': 'r-edit-missing-ver-http',
        },
        HTTP_HX_REQUEST='true',
    )
    assert res.status_code == 409
    existing.refresh_from_db()
    assert existing.notes == 'before'

    # Concurrent pause/delete while keeping a running feed raises conflict/deleted before state error.
    from tracker.exceptions import DeletedRecord
    from tracker.feed_sheets import _keep_running_breast

    live, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='r-keep-live-start',
        expected_version=None,
        now=dj_timezone.now(),
    )
    stale_ver = live.version
    paused, _r = press_side(
        actor=parent,
        baby=baby,
        side='left',
        idempotency_key='r-keep-live-pause',
        expected_version=live.version,
        now=dj_timezone.now(),
    )
    with pytest.raises(VersionConflict):
        _keep_running_breast(
            actor=parent,
            baby=baby,
            session=live,
            occurred_at=live.occurred_at,
            notes='after concurrent pause',
            idempotency_key='r-keep-stale',
            expected_version=stale_ver,
        )
    paused.delete(actor=parent, expected_version=paused.version)
    with pytest.raises(DeletedRecord):
        _keep_running_breast(
            actor=parent,
            baby=baby,
            session=live,
            occurred_at=live.occurred_at,
            notes='after concurrent delete',
            idempotency_key='r-keep-deleted',
            expected_version=stale_ver,
        )
