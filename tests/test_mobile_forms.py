"""Mobile form fields stay 16px, dark-themed, and safe-area aware."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / 'static/css/app.css').read_text()
BASE = (ROOT / 'templates/base.html').read_text()

FIELD_RULE = re.search(
    r'(?:^|\n)input,\s*select,\s*textarea\s*\{([^}]+)\}',
    CSS,
)
TEXTAREA_RULE = re.search(
    r'\ntextarea \{\n  min-height: 4\.5rem;\n  resize: vertical;\n\}',
    CSS,
)


def _rule_body(match: re.Match[str] | None) -> str:
    assert match is not None
    return match.group(1)


def _parent(client, *, username='synth_mobile_form_parent'):
    household, baby, actor = make_household(timezone='UTC')
    admin, _admin_membership = add_member(
        household, Role.ADMIN, actor=actor, username=f'{username}_admin'
    )
    parent, _membership = add_member(
        household, Role.PARENT, actor=actor, username=username
    )
    login(client, parent)
    return household, baby, parent, admin


def test_viewport_keeps_pinch_zoom_and_covers_safe_areas():
    assert 'width=device-width' in BASE
    assert 'initial-scale=1' in BASE
    assert 'viewport-fit=cover' in BASE
    assert 'maximum-scale' not in BASE
    assert 'user-scalable=no' not in BASE
    assert 'user-scalable=0' not in BASE


def test_form_controls_use_ios_safe_font_and_full_width_fit():
    body = _rule_body(FIELD_RULE)
    assert 'font-size: max(16px, 1rem)' in body
    assert 'font-family: inherit' in body
    assert 'width: 100%' in body
    assert 'max-width: 100%' in body
    assert 'box-sizing: border-box' in CSS
    assert TEXTAREA_RULE is not None


def test_form_controls_share_dark_theme_tokens():
    body = _rule_body(FIELD_RULE)
    assert 'color: var(--text)' in body
    assert 'background: var(--field-bg)' in body
    assert 'border: 1px solid var(--line)' in body
    assert 'border-radius: var(--field-radius)' in body
    assert 'padding: 0.55rem 0.7rem' in body
    assert '--field-bg:' in CSS
    assert 'color-scheme: dark' in CSS


def test_safe_area_padding_covers_header_tabbar_and_toast():
    header = re.search(r'\.app-header\s*\{([^}]+)\}', CSS)
    tabbar = re.search(r'\.tabbar\s*\{([^}]+)\}', CSS)
    toast = re.search(r'\.log-toast\s*\{([^}]+)\}', CSS)
    assert header is not None and tabbar is not None and toast is not None
    assert 'safe-area-inset-top' in header.group(1)
    assert 'position: sticky' in header.group(1)
    assert 'safe-area-inset-bottom' in tabbar.group(1)
    assert 'safe-area-inset-bottom' in toast.group(1)
    assert 'safe-area-inset-left' in toast.group(1)
    assert 'safe-area-inset-right' in toast.group(1)


def test_layout_clips_horizontal_overflow():
    assert 'overflow-x: clip' in CSS
    assert 'max-width: 100%' in CSS
    sheet = re.search(r'\.feed-sheet\s*\{([^}]+)\}', CSS)
    card = re.search(r'\.act-card\s*\{([^}]+)\}', CSS)
    assert sheet is not None and 'max-width: 100%' in sheet.group(1)
    assert card is not None and 'max-width: 100%' in card.group(1)


@pytest.mark.parametrize(
    ('path', 'needles'),
    [
        ('/login/', ['name="username"', 'name="password"']),
        (
            '/feeds/sheet/?kind=bottle',
            ['name="volume"', 'name="unit"', 'id="bottle-notes"'],
        ),
        ('/feeds/sheet/?kind=breast', ['id="breast-notes"', 'name="left_minutes"']),
        ('/feeds/sheet/?kind=solids', ['name="foods"', 'id="solids-notes"']),
        ('/feeds/sheet/?kind=combo', ['name="volume"', 'id="combo-notes"']),
        ('/pumps/sheet/', ['name="left_ml"', 'id="pump-notes"']),
        ('/diapers/sheet/', ['type="datetime-local"', 'id="diaper-notes"']),
        ('/sleeps/sheet/', ['id="sleep-notes"']),
        ('/history/', ['type="datetime-local"', 'name="notes"']),
        ('/password/', ['name="old_password"', 'name="new_password1"']),
        ('/portal/', ['name="email"', 'name="role"', 'name="timezone"']),
        ('/import/', ['type="file"', 'name="export"']),
    ],
)
def test_pages_and_sheets_render_interactive_fields(client, path, needles):
    _household, _baby, parent, admin = _parent(client)
    if path in {'/portal/', '/import/'}:
        client.logout()
        login(client, admin)
    elif path == '/login/':
        client.logout()
    else:
        login(client, parent)
    response = client.get(path)
    assert response.status_code == 200
    body = response.content.decode()
    if 'sheet/' not in path:
        assert '/static/css/app.css' in body
        assert 'viewport-fit=cover' in body
    for needle in needles:
        assert needle in body


def test_sheet_notes_are_textareas_not_unstyled_defaults(client):
    _parent(client)
    sheets = [
        client.get('/feeds/sheet/?kind=bottle').content.decode(),
        client.get('/feeds/sheet/?kind=breast').content.decode(),
        client.get('/pumps/sheet/').content.decode(),
        client.get('/diapers/sheet/').content.decode(),
        client.get('/sleeps/sheet/').content.decode(),
        client.get('/history/').content.decode(),
    ]
    for html in sheets:
        assert '<textarea' in html
        assert 'name="notes"' in html
