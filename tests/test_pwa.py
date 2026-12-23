"""PWA manifest, static-only service worker, and gunicorn worker flags."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.pwa import (
    CACHE_PREFIX,
    cache_name,
    manifest_payload,
    service_worker_script,
)

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parent.parent


def _parent(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_pwa_parent'
    )
    login(client, parent)
    return baby, parent


def test_manifest_starts_on_activity_and_lists_icons(client):
    response = client.get('/manifest.webmanifest')
    assert response.status_code == 200
    assert response['Content-Type'].startswith('application/manifest+json')
    payload = response.json()
    assert payload['start_url'] == '/'
    assert payload['scope'] == '/'
    assert payload['display'] == 'standalone'
    assert payload['name'] == 'Baby Tracker'
    sizes = {icon['sizes'] for icon in payload['icons']}
    assert sizes == {'192x192', '512x512'}
    for icon in payload['icons']:
        assert icon['src'].startswith('/static/icons/')
        icon_path = ROOT / icon['src'].lstrip('/')
        assert icon_path.is_file()
        assert icon_path.read_bytes()[:8] == b'\x89PNG\r\n\x1a\n'


def test_home_page_advertises_manifest_and_theme(client):
    body = client.get('/').content.decode()
    assert 'rel="manifest"' in body
    assert '/manifest.webmanifest' in body
    assert 'name="theme-color"' in body
    assert 'apple-touch-icon' in body
    assert 'apple-mobile-web-app-capable' in body


def test_service_worker_headers_and_static_only_cache(client):
    response = client.get('/sw.js')
    assert response.status_code == 200
    assert 'javascript' in response['Content-Type']
    assert response['Service-Worker-Allowed'] == '/'
    assert response['Cache-Control'] == 'no-cache'
    script = response.content.decode()
    assert cache_name() in script
    assert cache_name().startswith(CACHE_PREFIX)
    assert 'url.pathname.startsWith(STATIC_PREFIX)' in script
    assert 'SHELL.indexOf(url.pathname)' in script
    assert 'key.startsWith(CACHE_PREFIX)' in script
    assert "event.request.method !== 'GET'" in script
    assert 'cache.put' not in script
    for path in (
        '/login/',
        '/history/',
        '/export.csv',
        '/export.json',
        '/activity/partial/',
        'csrf',
        'csrftoken',
    ):
        assert path not in script
    assert '/static/css/app.css' in script
    assert '/static/js/app.js' in script
    assert '/static/icons/icon-192.png' in script


def test_service_worker_script_skips_non_static_paths():
    script = service_worker_script()
    assert 'STATIC_PREFIX = "/static/"' in script
    assert 'cache.put' not in script
    payload = manifest_payload()
    assert payload['start_url'] == '/'


def test_cache_name_tracks_shell_file_contents(tmp_path, monkeypatch):
    first = cache_name()
    css = tmp_path / 'app.css'
    css.write_text('body { color: red; }')
    monkeypatch.setattr('tracker.pwa.finders.find', lambda path: str(css))
    changed = cache_name()
    assert first != changed
    assert changed.startswith(CACHE_PREFIX)


def test_pwa_routes_reject_post(client):
    assert client.post('/manifest.webmanifest').status_code == 405
    assert client.post('/sw.js').status_code == 405
    assert client.head('/manifest.webmanifest').status_code == 200
    assert client.head('/sw.js').status_code == 200


def test_authenticated_html_and_json_stay_no_store(client):
    _parent(client)
    home = client.get('/')
    assert home.status_code == 200
    assert home['Cache-Control'] == 'no-store'
    assert 'csrf-token' in home.content.decode()
    marker = client.get('/timeline/marker/')
    assert marker.status_code == 200
    assert marker['Cache-Control'] == 'no-store'
    export = client.get('/export.json')
    assert export.status_code == 200
    assert export['Cache-Control'] == 'no-store'


def test_dockerfile_uses_two_workers_and_long_timeout():
    text = (ROOT / 'Dockerfile').read_text()
    assert '"--workers", "2"' in text
    assert '"--timeout", "120"' in text
    entrypoint = (ROOT / 'docker' / 'entrypoint.sh').read_text()
    assert 'manage.py migrate' not in entrypoint
    assert 'python /app/docker/migrate.py' not in entrypoint
