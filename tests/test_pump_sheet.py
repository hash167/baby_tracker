"""Pump sheet timers, amounts, audit actor, and household isolation."""

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.exceptions import VersionConflict
from tracker.extra_models import Role
from tracker.models import Event
from tracker.pumps import open_pump, press_pump, save_pump, set_pump_mode

pytestmark = pytest.mark.django_db


def _parent(client, *, username='synth_pump_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_side_timers_sum_amounts_and_audit_actor():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=5)
    left, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='pump-left',
        expected_version=None,
        now=start,
    )
    assert left.feed_state == 'active'
    assert left.history().get().actor_id == actor.pk
    assert open_pump(baby).pk == left.pk
    right, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='right',
        idempotency_key='pump-right',
        expected_version=left.version,
        now=start + timedelta(seconds=60),
    )
    assert right.archive['running'] == 'right'
    assert right.archive['left_seconds'] == 60
    paused, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='right',
        idempotency_key='pump-pause',
        expected_version=right.version,
        now=start + timedelta(seconds=90),
    )
    assert paused.feed_state == 'paused'
    saved, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='kept on the row',
        left_ml='30',
        right_ml='50',
        total_ml='',
        total_seconds=None,
        idempotency_key='pump-save',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(seconds=90),
    )
    assert saved.feed_state == 'finished'
    assert saved.notes == 'kept on the row'
    assert saved.archive['volume_ml'] == 80
    assert saved.left_seconds == 60
    assert saved.right_seconds == 30
    assert saved.history().filter(action='update').latest('seq').actor_id == actor.pk
    assert open_pump(baby) is None
    again, replayed = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='ignored',
        left_ml='1',
        right_ml='1',
        total_ml='',
        total_seconds=None,
        idempotency_key='pump-save',
        event_id=paused.pk,
        expected_version=saved.version,
        now=start + timedelta(seconds=90),
    )
    assert replayed is True and again.pk == saved.pk


def test_total_timer_edit_and_volume_validation():
    _household, baby, actor = make_household()
    start = timezone.now() - timedelta(minutes=2)
    running, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='total',
        idempotency_key='pump-total',
        expected_version=None,
        now=start,
    )
    paused, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='total',
        idempotency_key='pump-total-pause',
        expected_version=running.version,
        now=start + timedelta(seconds=45),
    )
    saved, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='total',
        notes='',
        left_ml='',
        right_ml='',
        total_ml='40',
        total_seconds=None,
        idempotency_key='pump-total-save',
        event_id=paused.pk,
        expected_version=paused.version,
        now=start + timedelta(seconds=45),
    )
    assert saved.archive['volume_ml'] == 40
    edited, _replay = save_pump(
        actor=actor,
        baby=baby,
        occurred_at=start,
        mode='total',
        notes='',
        left_ml='',
        right_ml='',
        total_ml='55',
        total_seconds=120,
        idempotency_key='pump-edit',
        event_id=saved.pk,
        expected_version=saved.version,
        now=timezone.now(),
    )
    assert edited.archive['volume_ml'] == 55
    assert edited.archive['duration_seconds'] == 120
    with pytest.raises(ValidationError):
        save_pump(
            actor=actor,
            baby=baby,
            occurred_at=start,
            mode='total',
            notes='',
            left_ml='',
            right_ml='',
            total_ml='nan',
            total_seconds=None,
            idempotency_key='pump-nan',
            now=start,
        )
    with pytest.raises(ValidationError):
        save_pump(
            actor=actor,
            baby=baby,
            occurred_at=start,
            mode='sides',
            notes='',
            left_ml='-1',
            right_ml='',
            total_ml='',
            total_seconds=None,
            idempotency_key='pump-neg',
            now=start,
        )
    switched, _replay = press_pump(
        actor=actor,
        baby=baby,
        target='left',
        idempotency_key='pump-mode-start',
        expected_version=None,
        now=start,
    )
    mode_event, _replay = set_pump_mode(
        actor=actor,
        baby=baby,
        mode='total',
        idempotency_key='pump-mode',
        expected_version=switched.version,
        now=start + timedelta(seconds=10),
    )
    assert mode_event.archive['mode'] == 'total'
    assert mode_event.feed_state == 'paused'


def test_pump_sheet_routes_audit_and_cross_household(client):
    _household, baby, parent = _parent(client)
    sheet = client.get('/pumps/sheet/')
    assert sheet.status_code == 200
    assert b'Pump' in sheet.content
    assert b'Start Left' in sheet.content
    when = timezone.now().strftime('%Y-%m-%dT%H:%M')
    started = client.post(
        '/pumps/',
        {
            'action': 'press',
            'side': 'left',
            'idempotency_key': 'http-pump-left',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started.status_code == 200
    pump = Event.objects.get(baby=baby, kind=Event.Kind.PUMP)
    assert pump.history().get().actor_id == parent.pk
    paused = client.post(
        '/pumps/',
        {
            'action': 'press',
            'side': 'left',
            'version': pump.version,
            'idempotency_key': 'http-pump-pause',
        },
        HTTP_HX_REQUEST='true',
    )
    assert paused.status_code == 200
    pump.refresh_from_db()
    saved = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'sides',
            'event_id': str(pump.pk),
            'version': pump.version,
            'occurred_at': when,
            'left_ml': '25',
            'right_ml': '15',
            'notes': 'http pump',
            'idempotency_key': 'http-pump-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    assert 'Saved Pump' in saved.content.decode()
    pump.refresh_from_db()
    assert pump.feed_state == 'finished'
    assert pump.archive['volume_ml'] == 40
    bad = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'occurred_at': when,
            'total_ml': 'inf',
            'idempotency_key': 'http-pump-bad',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad.status_code == 400
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _membership = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_pump_outsider'
    )
    foreign, _replay = save_pump(
        actor=outsider,
        baby=other_baby,
        occurred_at=timezone.now() - timedelta(minutes=5),
        mode='total',
        notes='foreign pump',
        left_ml='',
        right_ml='',
        total_ml='12',
        total_seconds=30,
        idempotency_key='foreign-pump',
    )
    login(client, parent)
    assert client.get(f'/pumps/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'occurred_at': when,
            'total_ml': '1',
            'notes': 'stolen',
            'idempotency_key': 'steal-pump',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 400
    foreign.refresh_from_db()
    assert foreign.notes == 'foreign pump'
    activity = client.get('/')
    assert b'data-open-pump' in activity.content
    history = client.get('/history/')
    assert b'data-open-pump' in history.content
    opened = client.get(f'/pumps/sheet/?event={pump.pk}')
    assert opened.status_code == 200
    assert b'http pump' in opened.content


def test_pump_review_fixes_finish_duration_auth_keys_and_bad_version(client):
    import re

    household, baby, admin = make_household(timezone='UTC')
    parent, _m = add_member(
        household, Role.PARENT, actor=admin, username='synth_pump_rev_parent'
    )
    caregiver, _m = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_pump_rev_caregiver'
    )
    login(client, parent)

    start = timezone.now() - timedelta(hours=2)
    running, _r = press_pump(
        actor=parent,
        baby=baby,
        target='left',
        idempotency_key='rev-run',
        expected_version=None,
        now=start,
    )
    finished, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='finished from running',
        left_ml='20',
        right_ml='10',
        total_ml='',
        total_seconds=600,
        idempotency_key='rev-save-running',
        expected_version=running.version,
        now=timezone.now(),
    )
    assert finished.feed_state == Event.FeedState.FINISHED
    assert finished.archive['running'] == ''
    assert finished.archive['duration_seconds'] == 600
    assert finished.feed_ended_at == start + timedelta(seconds=600)

    # Paused pump saved hours later sets feed_ended_at = occurred_at + duration.
    p_start = timezone.now() - timedelta(hours=3)
    p_run, _r = press_pump(
        actor=parent,
        baby=baby,
        target='total',
        idempotency_key='rev-p-run',
        expected_version=None,
        now=p_start,
    )
    p_paused, _r = press_pump(
        actor=parent,
        baby=baby,
        target='total',
        idempotency_key='rev-p-pause',
        expected_version=p_run.version,
        now=p_start + timedelta(minutes=10),
    )
    p_saved, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=p_start,
        mode='total',
        notes='',
        left_ml='',
        right_ml='',
        total_ml='30',
        total_seconds=None,
        idempotency_key='rev-p-save',
        expected_version=p_paused.version,
        now=timezone.now(),
    )
    assert p_saved.feed_ended_at == p_start + timedelta(minutes=10)

    # Sheet exposes data-duration and distinct idempotency keys across forms.
    sheet_html = client.get(f'/pumps/sheet/?event={finished.pk}').content.decode()
    assert 'data-duration="600"' in sheet_html
    idle_html = client.get('/pumps/sheet/').content.decode()
    keys = re.findall(r'name="idempotency_key" value="([^"]+)"', idle_html)
    assert len(keys) == 5 and len(set(keys)) == 5

    # Invalid version string returns friendly 400 (no int() literal leak).
    bad_ver = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'version': 'abc',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'rev-bad-ver',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad_ver.status_code == 400
    assert b'Enter a valid version.' in bad_ver.content
    assert b'invalid literal' not in bad_ver.content

    # press/mode must check can_edit_event against open_pump, not spoofed event_id.
    own_saved, _r = save_pump(
        actor=caregiver,
        baby=baby,
        occurred_at=timezone.now() - timedelta(hours=4),
        mode='total',
        notes='caregiver own',
        left_ml='',
        right_ml='',
        total_ml='15',
        total_seconds=120,
        idempotency_key='rev-cg-own',
    )
    other_run, _r = press_pump(
        actor=parent,
        baby=baby,
        target='left',
        idempotency_key='rev-parent-open',
        expected_version=None,
        now=timezone.now() - timedelta(minutes=5),
    )
    client.logout()
    login(client, caregiver)
    for act in ('press', 'mode'):
        denied = client.post(
            '/pumps/',
            {
                'action': act,
                'side': 'right',
                'mode': 'total',
                'event_id': str(own_saved.pk),
                'version': other_run.version,
                'idempotency_key': f'rev-spoof-{act}',
            },
            HTTP_HX_REQUEST='true',
        )
        assert denied.status_code == 403
    other_run.refresh_from_db()
    assert other_run.archive['running'] == 'left'

    # Notes-only edit on a saved sides-mode pump preserves overridden duration.
    edited_notes, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=start,
        mode='sides',
        notes='only notes updated',
        left_ml='20',
        right_ml='10',
        total_ml='',
        total_seconds=None,
        idempotency_key='rev-keep-override',
        event_id=finished.pk,
        expected_version=finished.version,
        now=timezone.now(),
    )
    assert edited_notes.notes == 'only notes updated'
    assert edited_notes.totals_overridden is True
    assert edited_notes.archive['duration_seconds'] == 600
    assert edited_notes.feed_ended_at == start + timedelta(seconds=600)

    # Stale press_pump with expected_version and no open pump raises VersionConflict.
    client.logout()
    login(client, parent)
    save_pump(
        actor=parent,
        baby=baby,
        occurred_at=timezone.now() - timedelta(minutes=5),
        mode='total',
        notes='close open run',
        left_ml='',
        right_ml='',
        total_ml='10',
        total_seconds=60,
        idempotency_key='rev-close-open',
        expected_version=other_run.version,
        now=timezone.now(),
    )
    with pytest.raises(VersionConflict):
        press_pump(
            actor=parent,
            baby=baby,
            target='left',
            idempotency_key='rev-stale-press-none',
            expected_version=other_run.version,
            now=timezone.now(),
        )

    # Non-numeric event_id returns friendly 400 without Django internals.
    bad_id = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'event_id': 'not-a-number',
            'version': '1',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'rev-bad-eid',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad_id.status_code == 400
    assert b'Check your input and try again.' in bad_id.content
    assert b'expected a number' not in bad_id.content

    # Manual pump sets feed_ended_at = occurred_at + duration.
    manual_start = timezone.now() - timedelta(hours=5)
    manual, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=manual_start,
        mode='total',
        notes='manual duration',
        left_ml='',
        right_ml='',
        total_ml='45',
        total_seconds=900,
        idempotency_key='rev-manual-end',
        now=timezone.now(),
    )
    assert manual.feed_ended_at == manual_start + timedelta(seconds=900)

    # Switching mode without typing duration preserves overridden duration_seconds.
    switched, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=manual_start,
        mode='sides',
        notes='switched to sides',
        left_ml='20',
        right_ml='25',
        total_ml='',
        total_seconds=None,
        idempotency_key='rev-mode-keep-override',
        event_id=manual.pk,
        expected_version=manual.version,
        now=timezone.now(),
    )
    assert switched.totals_overridden is True
    assert switched.archive['duration_seconds'] == 900
    assert switched.feed_ended_at == manual_start + timedelta(seconds=900)

    back_to_total, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=manual_start,
        mode='total',
        notes='back to total',
        left_ml='',
        right_ml='',
        total_ml='45',
        total_seconds=None,
        idempotency_key='rev-mode-back-total',
        event_id=switched.pk,
        expected_version=switched.version,
        now=timezone.now(),
    )
    assert back_to_total.archive['left'] is None
    assert back_to_total.archive['right'] is None
    assert back_to_total.archive['duration_seconds'] == 900

    # Switching a timed sides pump to total preserves elapsed duration.
    from tracker.pumps import shown_duration

    t0 = timezone.now() - timedelta(minutes=20)
    timed, _r = press_pump(
        actor=parent,
        baby=baby,
        target='left',
        idempotency_key='rev-switch-start',
        expected_version=None,
        now=t0,
    )
    switched_open, _r = set_pump_mode(
        actor=parent,
        baby=baby,
        mode='total',
        idempotency_key='rev-switch-to-total',
        expected_version=timed.version,
        now=t0 + timedelta(minutes=5),
    )
    assert shown_duration(switched_open, now=t0 + timedelta(minutes=5)) == 300
    finished_total, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=t0,
        mode='total',
        notes='after mode switch',
        left_ml='',
        right_ml='',
        total_ml='70',
        total_seconds=None,
        idempotency_key='rev-switch-save-total',
        event_id=switched_open.pk,
        expected_version=switched_open.version,
        now=t0 + timedelta(minutes=5),
    )
    assert finished_total.archive['duration_seconds'] == 300
    assert finished_total.archive['total_seconds'] == 300
    assert finished_total.archive['volume_ml'] == 70

    # Switching total -> sides with blank side amounts preserves volume_ml and duration.
    switched_sides, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=t0,
        mode='sides',
        notes='switched back to sides without retyping ml',
        left_ml='',
        right_ml='',
        total_ml='',
        total_seconds=None,
        idempotency_key='rev-switch-back-sides',
        event_id=finished_total.pk,
        expected_version=finished_total.version,
        now=t0 + timedelta(minutes=6),
    )
    assert switched_sides.archive['volume_ml'] == 70
    assert switched_sides.archive['duration_seconds'] == 300

    # A follow-up notes-only edit in sides mode with blank side fields keeps volume_ml.
    follow_up_sides, _r = save_pump(
        actor=parent,
        baby=baby,
        occurred_at=t0,
        mode='sides',
        notes='second edit with blank side fields',
        left_ml='',
        right_ml='',
        total_ml='',
        total_seconds=None,
        idempotency_key='rev-switch-back-sides-2',
        event_id=switched_sides.pk,
        expected_version=switched_sides.version,
        now=t0 + timedelta(minutes=7),
    )
    assert follow_up_sides.archive['volume_ml'] == 70
    assert follow_up_sides.archive['duration_seconds'] == 300

    # Validation error re-render echoes submitted total_hours and total_minutes.
    err = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'total_hours': '1',
            'total_minutes': '25',
            'total_ml': 'not-a-number',
            'occurred_at': t0.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'rev-echo-duration',
        },
        HTTP_HX_REQUEST='true',
    )
    assert err.status_code == 400
    body = err.content.decode()
    assert 'name="total_hours" inputmode="numeric" value="1"' in body
    assert 'name="total_minutes" inputmode="numeric" value="25"' in body


def test_pump_sheet_supports_seconds_in_display_and_manual_entry(client):
    _household, baby, _parent_user = _parent(client, username='synth_pump_seconds')
    sheet = client.get('/pumps/sheet/')
    assert sheet.status_code == 200
    sheet_body = sheet.content.decode()
    assert 'id="pump-seconds">0<' in sheet_body
    assert 'name="total_seconds"' in sheet_body
    assert '0 H 0 M 0 S' in sheet_body

    when = (timezone.now() - timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M')
    saved = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'total_hours': '0',
            'total_minutes': '12',
            'total_seconds': '35',
            'total_ml': '45',
            'occurred_at': when,
            'notes': 'seconds test',
            'idempotency_key': 'pump-hms-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200
    pump = Event.objects.get(baby=baby, kind=Event.Kind.PUMP)
    assert pump.archive['duration_seconds'] == 12 * 60 + 35

    reopened = client.get(f'/pumps/sheet/?event={pump.pk}')
    assert reopened.status_code == 200
    reopened_body = reopened.content.decode()
    assert 'id="pump-minutes">12<' in reopened_body
    assert 'id="pump-seconds">35<' in reopened_body
    assert '0 H 12 M 35 S' in reopened_body

    secs_only = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'total_hours': '',
            'total_minutes': '',
            'total_seconds': '42',
            'total_ml': '10',
            'occurred_at': when,
            'idempotency_key': 'pump-secs-only',
        },
        HTTP_HX_REQUEST='true',
    )
    assert secs_only.status_code == 200
    latest = (
        Event.objects.filter(baby=baby, kind=Event.Kind.PUMP).exclude(pk=pump.pk).get()
    )
    assert latest.archive['duration_seconds'] == 42

    neg = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'total_hours': '0',
            'total_minutes': '5',
            'total_seconds': '-3',
            'total_ml': '20',
            'occurred_at': when,
            'idempotency_key': 'pump-neg-secs',
        },
        HTTP_HX_REQUEST='true',
    )
    assert neg.status_code == 400
    neg_body = neg.content.decode()
    assert 'Duration cannot be negative.' in neg_body
    assert 'name="total_seconds" inputmode="numeric" value="-3"' in neg_body
    assert 'data-duration-entry hidden' not in neg_body

    bad = client.post(
        '/pumps/',
        {
            'action': 'save',
            'mode': 'total',
            'total_seconds': 'abc',
            'occurred_at': when,
            'idempotency_key': 'pump-bad-secs',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad.status_code == 400
    assert 'whole numbers' in bad.content.decode()
