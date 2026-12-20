"""App start, tab bar, and breastfeed clock edits. Synthetic data only."""

from __future__ import annotations

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.models import Event

pytestmark = pytest.mark.django_db


def _parent(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_shell_parent'
    )
    login(client, parent)
    return baby, parent


def test_manifest_starts_on_activity(client):
    response = client.get('/manifest.webmanifest')
    assert response.status_code == 200
    assert response.json()['start_url'] == '/'


def test_tabbar_has_four_svg_tabs_and_no_guides(client):
    _parent(client)
    page = client.get('/')
    assert page.status_code == 200
    body = page.content.decode()
    nav = body.split('<nav class="tabbar"', 1)[1].split('</nav>', 1)[0]
    assert 'Guides' not in nav
    assert nav.count('<svg') == 4
    for label in ('Activity', 'History', 'Trends', 'Account'):
        assert label in nav
    assert '▣' not in nav
    assert '☰' not in nav


def test_breast_sheet_edits_minutes_and_seconds_in_place(client):
    baby, _parent_user = _parent(client)
    sheet = client.get('/feeds/sheet/?kind=breast')
    assert sheet.status_code == 200
    html = sheet.content.decode()
    assert 'data-edit-minutes' not in html
    assert 'minute-entry' not in html
    assert '✎' not in html
    for name in ('left_minutes', 'left_seconds', 'right_minutes', 'right_seconds'):
        assert f'name="{name}"' in html
        assert 'inputmode="numeric"' in html
    assert 'aria-label="Left minutes"' in html
    assert 'aria-label="Right seconds"' in html

    created = client.post(
        '/feeds/sheet/',
        {
            'kind': 'breast',
            'action': 'save',
            'idempotency_key': 'breast-clock-new',
            'left_minutes': '2',
            'left_seconds': '15',
            'right_minutes': '1',
            'right_seconds': '5',
            'notes': 'typed clock',
            'clock_edited': '1',
            'occurred_at': timezone.now().replace(microsecond=0).isoformat(),
        },
    )
    assert created.status_code == 200
    event = Event.objects.get(baby=baby, notes='typed clock')
    assert event.left_seconds == 135
    assert event.right_seconds == 65

    edited = client.post(
        '/feeds/sheet/',
        {
            'kind': 'breast',
            'action': 'save',
            'idempotency_key': 'breast-clock-edit',
            'event_id': str(event.pk),
            'version': str(event.version),
            'left_minutes': '3',
            'left_seconds': '4',
            'right_minutes': '0',
            'right_seconds': '40',
            'notes': 'typed clock',
            'clock_edited': '1',
            'occurred_at': event.occurred_at.isoformat(),
        },
    )
    assert edited.status_code == 200
    event.refresh_from_db()
    assert event.left_seconds == 184
    assert event.right_seconds == 40
