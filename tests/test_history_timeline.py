"""History day views and diaper quick-log routes. Synthetic data only."""

from datetime import datetime, timezone

import pytest
from django.utils import timezone as dj_timezone

from tests.helpers import add_member, login, make_household
from tracker.diapers import create_diaper
from tracker.extra_models import Role
from tracker.models import Event
from tracker.summary import events_on_day

pytestmark = pytest.mark.django_db
UTC = timezone.utc


def _parent(client, *, timezone='UTC'):
    household, baby, admin = make_household(timezone=timezone)
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_history_parent'
    )
    login(client, parent)
    return household, baby, parent


def test_history_requires_login_and_lists_the_local_day(client):
    anon = client.get('/history/')
    assert anon.status_code == 200 and 'id="history-tab"' in anon.content.decode()
    assert client.get('/timeline/').status_code == 302
    _household, baby, parent = _parent(client)
    create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='wet',
        occurred_at=dj_timezone.now(),
        notes='listed',
        idempotency_key='day-1',
    )
    page = client.get('/history/')
    body = page.content.decode()
    assert page.status_code == 200 and 'Wet' in body and 'listed' in body
    assert (
        'Nothing recorded for this day.'
        in client.get('/timeline/2026-01-01/').content.decode()
    )
    assert client.get('/timeline/not-a-day/').status_code == 404
    assert client.get('/timeline/0001-01-01/').status_code == 404
    assert client.get('/timeline/9999-12-31/').status_code == 404
    assert client.head('/history/').status_code == 200
    event = Event.objects.get()
    trail = client.get(f'/events/{event.pk}/history/')
    assert trail.status_code == 200 and 'Entry history' in trail.content.decode()


def test_diaper_quick_log_replay_and_timeline_partial(client):
    _household, baby, parent = _parent(client)
    payload = {
        'diaper_type': 'both',
        'idempotency_key': 'ui-key-1',
        'notes': 'keep off the toast',
        'texture': 'solid',
    }
    saved = client.post('/diapers/', payload, HTTP_HX_REQUEST='true')
    assert saved.status_code == 200
    text = saved.content.decode()
    assert 'Saved Wet + dirty diaper' in text and 'keep off the toast' not in text
    again = client.post('/diapers/', payload, HTTP_HX_REQUEST='true')
    assert 'already recorded' in again.content.decode()
    assert Event.objects.filter(kind=Event.Kind.DIAPER).count() == 1
    event = Event.objects.get()
    assert event.archive['dirty_texture'] == 'solid'
    assert event.history().get().actor_id == parent.pk
    day = baby.household.local_date(event.occurred_at).isoformat()
    partial = client.get(f'/timeline/partial/?day={day}')
    assert partial.status_code == 200 and 'Wet + dirty' in partial.content.decode()
    marker = client.get('/timeline/marker/')
    assert marker.status_code == 200
    etag = marker['ETag']
    assert etag.startswith('"') and etag.endswith('"')
    assert client.get('/timeline/marker/', HTTP_IF_NONE_MATCH=etag).status_code == 304
    assert (
        client.get('/timeline/marker/', HTTP_IF_NONE_MATCH=f'W/{etag}').status_code
        == 304
    )
    assert (
        client.get(
            '/timeline/marker/', HTTP_IF_NONE_MATCH=f'"other", {etag}'
        ).status_code
        == 304
    )
    bad = client.post(
        '/diapers/',
        {'diaper_type': 'nope', 'idempotency_key': 'bad'},
        HTTP_HX_REQUEST='true',
    )
    assert bad.status_code == 400
    assert 'id="history-tab"' not in bad.content.decode()

    plain_bad = client.post(
        '/diapers/',
        {'diaper_type': 'nope', 'idempotency_key': 'plain-bad'},
    )
    assert plain_bad.status_code == 400
    plain_body = plain_bad.content.decode()
    assert 'id="history-tab"' in plain_body
    assert 'role="alert"' in plain_body


def test_history_hides_another_household_and_groups_by_zone(client):
    household, baby, parent = _parent(client)
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _m = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_other_parent'
    )
    foreign, _r = create_diaper(
        actor=outsider,
        baby=other_baby,
        diaper_type='dry',
        occurred_at=datetime(2026, 6, 15, 15, tzinfo=UTC),
        notes='',
        idempotency_key='foreign',
    )
    login(client, parent)
    assert client.get(f'/events/{foreign.pk}/history/').status_code == 404
    late, _r = create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='wet',
        occurred_at=datetime(2026, 6, 15, 23, 59, tzinfo=UTC),
        notes='',
        idempotency_key='late',
    )
    early, _r = create_diaper(
        actor=parent,
        baby=baby,
        diaper_type='dry',
        occurred_at=datetime(2026, 6, 16, 0, 1, tzinfo=UTC),
        notes='',
        idempotency_key='early',
    )
    assert list(events_on_day(baby, late.occurred_at.date())) == [late]
    household.timezone = 'America/Los_Angeles'
    household.save(actor=parent, expected_version=household.version)
    baby.household.refresh_from_db()
    assert {row.pk for row in events_on_day(baby, datetime(2026, 6, 15).date())} == {
        late.pk,
        early.pk,
    }
    page = client.get('/timeline/2026-06-15/').content.decode()
    # 2026-06-15 23:59 UTC is 4:59 PM PDT; 2026-06-16 00:01 UTC is 5:01 PM PDT.
    assert '4:59 PM' in page and '5:01 PM' in page
    assert page.count('class="day-header"') == 1


def test_diaper_form_uses_required_radios_and_error_guards(client, monkeypatch):
    _household, _baby, _parent_user = _parent(client)
    body = client.get('/history/').content.decode()
    assert 'type="radio" name="diaper_type"' in body
    assert 'required' in body
    assert 'button type="submit" name="diaper_type"' not in body
    assert '<button type="submit">Log diaper</button>' in body

    bad_hx = client.post(
        '/diapers/',
        {'diaper_type': 'nope', 'idempotency_key': 'swap-err'},
        HTTP_HX_REQUEST='true',
    )
    assert bad_hx.status_code == 400
    assert bad_hx.headers.get('X-Swap-Error') == '1'

    for stamp in ('0001-01-01T00:00', '9999-12-31T23:59', '2099-01-01T00:00'):
        res = client.post(
            '/diapers/',
            {
                'diaper_type': 'wet',
                'occurred_at': stamp,
                'idempotency_key': f'bound-{stamp}',
            },
            HTTP_HX_REQUEST='true',
        )
        assert res.status_code == 400
        assert res.headers.get('X-Swap-Error') == '1'
    assert Event.objects.filter(kind=Event.Kind.DIAPER).count() == 0

    monkeypatch.setattr('tracker.views.can_view', lambda _membership: False)
    assert client.get('/timeline/').status_code == 403
    assert client.get('/timeline/partial/').status_code == 403
    assert client.get('/timeline/marker/').status_code == 403
