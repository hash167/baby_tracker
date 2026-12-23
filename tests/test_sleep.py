"""Sleep start/stop/save, one open sleep, and household isolation."""

import re
from datetime import datetime, timedelta, timezone

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.models import Event
from tracker.sleeps import (
    _is_open_sleep_conflict,
    open_sleep,
    save_sleep,
    start_sleep,
    stop_sleep,
)

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _parent(client, *, username='synth_sleep_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_start_stop_save_and_one_open_sleep():
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    event, replay = start_sleep(
        actor=actor, baby=baby, occurred_at=start, idempotency_key='s1', now=start
    )
    assert replay is False and event.sleep_active is True
    later = start + timedelta(minutes=5)
    again, _replay = start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=later,
        idempotency_key='s2',
        now=later,
    )
    assert again.pk == event.pk
    assert Event.objects.filter(baby=baby, sleep_active=True).count() == 1
    stopped, _replay = stop_sleep(
        actor=actor,
        baby=baby,
        idempotency_key='stop-1',
        expected_version=event.version,
        now=start + timedelta(minutes=12),
    )
    assert stopped.sleep_active is False
    assert stopped.archive['duration_seconds'] == 12 * 60
    assert open_sleep(baby) is None
    saved, _replay = save_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start,
        ended_at=start + timedelta(minutes=20),
        notes='quiet nap',
        idempotency_key='save-1',
        expected_version=stopped.version,
        event_id=stopped.pk,
        now=start + timedelta(minutes=20),
    )
    assert saved.notes == 'quiet nap' and saved.archive['duration_seconds'] == 1200
    assert saved.history().filter(action='update').exists()
    duplicate = Event(
        baby=baby,
        kind=Event.Kind.SLEEP,
        occurred_at=start,
        recorded_at=start,
        sleep_active=True,
        archive={'duration_seconds': '', 'ended_at': ''},
    )
    start_sleep(
        actor=actor,
        baby=baby,
        occurred_at=start + timedelta(hours=2),
        idempotency_key='s3',
        now=start + timedelta(hours=2),
    )
    with pytest.raises(ValidationError):
        duplicate.save(actor=actor)
    with pytest.raises(ValidationError, match='already has an open sleep'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=None,
            notes='',
            idempotency_key='clear-blocked',
            expected_version=saved.version,
            event_id=saved.pk,
            now=start + timedelta(hours=2),
        )


def test_sleep_sheet_routes_and_cross_household_isolation(client):
    _household, baby, parent = _parent(client)
    sheet = client.get('/sleeps/sheet/')
    assert sheet.status_code == 200 and 'Start Timer' in sheet.content.decode()
    start = dj_timezone.now() - timedelta(hours=1)
    started = client.post(
        '/sleeps/',
        {
            'action': 'start',
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'http-start',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started.status_code == 200 and b'Stop Timer' in started.content
    event = open_sleep(baby)
    assert event.history().get().actor_id == parent.pk
    stopped = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'version': event.version,
            'idempotency_key': 'http-stop',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stopped.status_code == 200
    event.refresh_from_db()
    saved = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(event.pk),
            'version': event.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': (start + timedelta(minutes=25)).strftime('%Y-%m-%dT%H:%M'),
            'notes': 'http nap',
            'idempotency_key': 'http-save',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved.status_code == 200 and 'Saved Sleep' in saved.content.decode()
    event.refresh_from_db()
    assert event.notes == 'http nap' and event.sleep_active is False
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_sleep_outsider'
    )
    foreign, _replay = start_sleep(
        actor=outsider,
        baby=other_baby,
        occurred_at=start,
        idempotency_key='foreign-sleep',
        now=start,
    )
    login(client, parent)
    assert client.get(f'/sleeps/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': (start + timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M'),
            'idempotency_key': 'steal-sleep',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 400
    foreign.refresh_from_db()
    assert foreign.sleep_active is True
    assert client.get('/sleeps/sheet/').status_code == 200


def test_sleep_conflict_helpers_preserve_unrelated_errors(monkeypatch):
    _household, baby, actor = make_household()
    start = datetime(2026, 11, 27, 15, tzinfo=UTC)
    existing, _replay = start_sleep(
        actor=actor, baby=baby, occurred_at=start, idempotency_key='open-1', now=start
    )
    duplicate = Event(
        baby=baby,
        kind=Event.Kind.SLEEP,
        occurred_at=start,
        recorded_at=start,
        sleep_active=True,
        archive={'duration_seconds': '', 'ended_at': ''},
    )
    with pytest.raises(ValidationError) as real_conflict:
        duplicate.save(actor=actor)
    assert _is_open_sleep_conflict(real_conflict.value) is True

    calls = iter([None, existing])
    monkeypatch.setattr('tracker.sleeps.open_sleep', lambda _baby: next(calls))

    def raise_validation(self, *args, **kwargs):
        raise ValidationError('bad note')

    monkeypatch.setattr(Event, 'save', raise_validation)
    with pytest.raises(ValidationError, match='bad note'):
        start_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start + timedelta(minutes=10),
            idempotency_key='start-val-err',
            now=start + timedelta(minutes=10),
        )

    calls = iter([None, existing])
    monkeypatch.setattr('tracker.sleeps.open_sleep', lambda _baby: next(calls))

    def raise_integrity(self, *args, **kwargs):
        raise IntegrityError('other_constraint')

    monkeypatch.setattr(Event, 'save', raise_integrity)
    with pytest.raises(IntegrityError, match='other_constraint'):
        start_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start + timedelta(minutes=15),
            idempotency_key='start-int-err',
            now=start + timedelta(minutes=15),
        )

    monkeypatch.setattr('tracker.sleeps.open_sleep', lambda _baby: existing)
    monkeypatch.setattr(Event, 'save', raise_validation)
    with pytest.raises(ValidationError, match='bad note'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=start + timedelta(minutes=20),
            notes='edited',
            idempotency_key='save-val-err',
            now=start + timedelta(minutes=20),
        )

    monkeypatch.setattr(Event, 'save', raise_integrity)
    with pytest.raises(IntegrityError, match='other_constraint'):
        save_sleep(
            actor=actor,
            baby=baby,
            occurred_at=start,
            ended_at=start + timedelta(minutes=20),
            notes='edited',
            idempotency_key='save-int-err',
            now=start + timedelta(minutes=20),
        )


def test_stop_sleep_rejects_mismatched_event_id(client):
    _household, baby, parent = _parent(client)
    start = dj_timezone.now() - timedelta(minutes=30)
    old_sleep, _replay = start_sleep(
        actor=parent, baby=baby, occurred_at=start, idempotency_key='s-old', now=start
    )
    stop_sleep(
        actor=parent,
        baby=baby,
        idempotency_key='stop-old',
        expected_version=old_sleep.version,
        now=start + timedelta(minutes=10),
    )
    new_sleep, _replay = start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=start + timedelta(minutes=15),
        idempotency_key='s-new',
        now=start + timedelta(minutes=15),
    )
    with pytest.raises(ValidationError, match='no longer running'):
        stop_sleep(
            actor=parent,
            baby=baby,
            idempotency_key='stop-stale',
            expected_version=new_sleep.version,
            event_id=old_sleep.pk,
            now=start + timedelta(minutes=20),
        )
    new_sleep.refresh_from_db()
    assert new_sleep.sleep_active is True

    response = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'event_id': str(old_sleep.pk),
            'version': new_sleep.version,
            'idempotency_key': 'http-stop-stale',
        },
        HTTP_HX_REQUEST='true',
    )
    assert response.status_code == 400
    assert b'That sleep is no longer running.' in response.content
    new_sleep.refresh_from_db()
    assert new_sleep.sleep_active is True


def test_sleep_sheet_distinct_keys_old_overnight_days_and_readonly_notes(client):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_sleep_sheet_parent'
    )
    login(client, parent)
    idle_html = client.get('/sleeps/sheet/').content.decode()
    idle_keys = re.findall(r'name="idempotency_key" value="([^"]+)"', idle_html)
    assert len(idle_keys) == 2 and len(set(idle_keys)) == 2

    start = dj_timezone.now() - timedelta(days=20, hours=2)
    end = start + timedelta(days=1)
    past, _replay = save_sleep(
        actor=parent,
        baby=baby,
        occurred_at=start,
        ended_at=end,
        notes='parent note',
        idempotency_key='old-overnight',
        now=end,
    )
    past_html = client.get(f'/sleeps/sheet/?event={past.pk}').content.decode()
    assert f'data-value="{start.astimezone(UTC).date().isoformat()}"' in past_html
    assert f'data-value="{end.astimezone(UTC).date().isoformat()}"' in past_html

    caregiver, _m = add_member(
        household, Role.CAREGIVER, actor=admin, username='synth_sleep_caregiver'
    )
    client.logout()
    login(client, caregiver)
    readonly_html = client.get(f'/sleeps/sheet/?event={past.pk}').content.decode()
    assert re.search(r'<textarea[^>]*id="sleep-notes"[^>]*disabled', readonly_html)

    client.logout()
    login(client, parent)
    active_start = dj_timezone.now() - timedelta(minutes=15)
    start_sleep(
        actor=parent,
        baby=baby,
        occurred_at=active_start,
        idempotency_key='active-for-keys',
        now=active_start,
    )
    running_html = client.get('/sleeps/sheet/').content.decode()
    running_keys = re.findall(r'name="idempotency_key" value="([^"]+)"', running_html)
    assert len(running_keys) == 2 and len(set(running_keys)) == 2

    conflict = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(past.pk),
            'version': past.version + 99,
            'occurred_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': end.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'stale edit',
            'idempotency_key': 'conflict-past',
        },
        HTTP_HX_REQUEST='true',
    )
    assert conflict.status_code == 409
    assert f'data-event-id="{past.pk}"'.encode() in conflict.content

    invalid = client.post(
        '/sleeps/',
        {
            'action': 'save',
            'event_id': str(past.pk),
            'version': past.version,
            'occurred_at': end.strftime('%Y-%m-%dT%H:%M'),
            'ended_at': start.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'bad range',
            'idempotency_key': 'invalid-past',
        },
        HTTP_HX_REQUEST='true',
    )
    assert invalid.status_code == 400
    assert f'data-event-id="{past.pk}"'.encode() in invalid.content


def test_sleep_review_fixes_zone_create_guard_start_now_and_failure_log(
    client, monkeypatch, caplog
):
    from tracker.sleeps import log_sleep_failure

    _household, _baby, parent = _parent(client)
    idle_html = client.get('/sleeps/sheet/').content.decode()
    assert 'data-start-touched="0"' in idle_html
    assert 'name="action" value="start"' in idle_html
    assert 'name="occurred_at" value=""' in idle_html
    assert client.get('/sleeps/sheet/?event=not-a-uuid').status_code == 404

    before = dj_timezone.now()
    started = client.post(
        '/sleeps/',
        {'action': 'start', 'occurred_at': '', 'idempotency_key': 'start-now'},
        HTTP_HX_REQUEST='true',
    )
    after = dj_timezone.now()
    assert started.status_code == 200
    event = Event.objects.get(kind=Event.Kind.SLEEP)
    assert before <= event.occurred_at <= after

    # Reset open sleep and verify non-creator cannot see Start Timer / Save.
    stop_sleep(
        actor=parent,
        baby=event.baby,
        idempotency_key='stop-for-viewer',
        expected_version=event.version,
        now=after,
    )
    monkeypatch.setattr('tracker.views.can_create', lambda _membership: False)
    readonly_new = client.get('/sleeps/sheet/').content.decode()
    assert 'data-editable="0"' in readonly_new
    assert 'Start Timer' not in readonly_new
    assert 'class="sleep-save"' not in readonly_new
    assert re.search(
        r'<button[^>]*data-toggle-picker="start"[^>]*disabled', readonly_new
    )
    assert re.search(r'<button[^>]*data-clear-end[^>]*disabled', readonly_new)
    assert re.search(r'<textarea[^>]*id="sleep-notes"[^>]*disabled', readonly_new)
    assert re.search(r'data-server-now="[^"]*\.\d{3}[+\-Z]', readonly_new)

    event.refresh_from_db()
    exact_html = client.get(f'/sleeps/sheet/?event={event.pk}').content.decode()
    assert (
        f'id="sleep-start-value" value="{event.occurred_at.isoformat()}"' in exact_html
    )
    assert f'id="sleep-end-value" value="{event.archive["ended_at"]}"' in exact_html
    assert re.search(r'data-start="[^"]*\.\d{3}[+\-Z]', exact_html)

    # Atomic stop with edited start time.
    monkeypatch.undo()
    run_start = dj_timezone.now() - timedelta(minutes=20)
    edited_start = run_start - timedelta(minutes=15)
    running, _replay = start_sleep(
        actor=parent,
        baby=event.baby,
        occurred_at=run_start,
        idempotency_key='run-for-stop-edit',
        now=run_start,
    )
    stop_res = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'event_id': str(running.pk),
            'version': running.version,
            'occurred_at': edited_start.isoformat(),
            'idempotency_key': 'stop-with-start-edit',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stop_res.status_code == 200
    running.refresh_from_db()
    assert running.sleep_active is False
    assert running.occurred_at == edited_start

    # Invalid stored timezone falls back to resolved zone key (UTC) in data-zone.
    from tracker.views import _sleep_sheet_context

    monkeypatch.setattr('tracker.views.zone_or_utc', lambda _raw: UTC)
    fallback_request = client.get('/sleeps/sheet/').wsgi_request
    fallback_request.household.timezone = 'Not/A_Zone'
    assert _sleep_sheet_context(fallback_request)['zone'] == 'UTC'
    fallback_html = client.get('/sleeps/sheet/').content.decode()
    assert 'data-zone="UTC"' in fallback_html

    sample_note = 'do-not-log-notes'
    try:
        raise RuntimeError(sample_note)
    except RuntimeError as exc:
        with caplog.at_level('ERROR', logger='tracker.sleeps'):
            log_sleep_failure(exc)
    assert 'RuntimeError' in caplog.text
    assert 'test_sleep.py' in caplog.text
    assert sample_note not in caplog.text

    # Start and Stop preserve typed notes and chosen ended_at.
    monkeypatch.undo()
    idle_form = client.get('/sleeps/sheet/').content.decode()
    assert 'name="notes" value=""' in idle_form
    draft_start = dj_timezone.now() - timedelta(minutes=25)
    draft_end = draft_start + timedelta(minutes=12)
    started_with_note = client.post(
        '/sleeps/',
        {
            'action': 'start',
            'occurred_at': draft_start.isoformat(),
            'notes': 'start draft note',
            'idempotency_key': 'start-with-note',
        },
        HTTP_HX_REQUEST='true',
    )
    assert started_with_note.status_code == 200
    assert 'name="ended_at" value=""' in started_with_note.content.decode()
    active_sleep = open_sleep(event.baby)
    assert active_sleep.notes == 'start draft note'
    stopped_with_draft = client.post(
        '/sleeps/',
        {
            'action': 'stop',
            'event_id': str(active_sleep.pk),
            'version': active_sleep.version,
            'ended_at': draft_end.isoformat(),
            'notes': 'stop draft note',
            'idempotency_key': 'stop-with-draft',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stopped_with_draft.status_code == 200
    active_sleep.refresh_from_db()
    assert active_sleep.notes == 'stop draft note'
    assert active_sleep.archive['ended_at'] == draft_end.isoformat()
