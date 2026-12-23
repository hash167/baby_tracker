"""Tests for default tab loading (Activity) and tab navigation."""

from __future__ import annotations

import re

import pytest
from django.conf import settings

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role


def _tabbar_html(response) -> str:
    body = response.content.decode()
    match = re.search(r'<nav class="tabbar"[^>]*>(.*?)</nav>', body, re.DOTALL)
    assert match is not None, 'Primary tab bar not found in response.'
    return match.group(1)


def _tab_links(response) -> dict[str, str]:
    nav = _tabbar_html(response)
    links: dict[str, str] = {}
    for match in re.finditer(r'<a\b[^>]*>.*?</a>', nav, re.DOTALL):
        anchor = match.group(0)
        label_match = re.search(r'<span>([^<]+)</span>', anchor)
        assert label_match is not None, f'Tab link missing label: {anchor}'
        links[label_match.group(1).strip()] = anchor
    return links


def test_app_root_opens_activity_tab_not_history(client):
    response = client.get('/')
    assert response.status_code == 200
    assert response.context['active_tab'] == 'activity'
    body = response.content.decode()
    assert 'id="activity-tab"' in body
    assert 'id="history-tab"' not in body
    assert '<h1>Activity</h1>' in body

    tabs = _tab_links(response)
    assert list(tabs.keys()) == ['Activity', 'History']
    assert 'aria-current="page"' in tabs['Activity']
    assert 'aria-current="page"' not in tabs['History']


def test_activity_route_renders_activity_tab(client):
    response = client.get('/activity/')
    assert response.status_code == 200
    assert response.context['active_tab'] == 'activity'
    tabs = _tab_links(response)
    assert 'aria-current="page"' in tabs['Activity']
    assert 'aria-current="page"' not in tabs['History']


@pytest.mark.django_db
def test_history_route_renders_history_tab(client):
    household, _baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_tab_parent'
    )
    login(client, parent)
    response = client.get('/history/')
    assert response.status_code == 200
    assert response.context['active_tab'] == 'history'
    body = response.content.decode()
    assert 'id="history-tab"' in body
    assert 'id="activity-tab"' not in body
    assert '<h1>History</h1>' in body

    tabs = _tab_links(response)
    assert 'aria-current="page"' in tabs['History']
    assert 'aria-current="page"' not in tabs['Activity']


def test_login_redirect_defaults_to_activity_root():
    assert settings.LOGIN_REDIRECT_URL == '/'


def test_tab_routes_reject_post(client):
    assert client.post('/').status_code == 405
    assert client.post('/activity/').status_code == 405
    assert client.post('/history/').status_code == 405
