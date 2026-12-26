"""Installable shell: web app manifest and a static-only service worker."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static

CACHE_PREFIX = 'shell-static-'
SHELL_STATIC = (
    'css/app.css',
    'js/app.js',
    'js/sleep.js',
    'js/feed.js',
    'js/pump.js',
    'js/diaper.js',
    'js/htmx.min.js',
    'icons/icon-192.png',
    'icons/icon-512.png',
)


def static_prefix() -> str:
    prefix = '/' + str(settings.STATIC_URL).lstrip('/')
    if not prefix.endswith('/'):
        prefix += '/'
    return prefix


def shell_urls() -> list[str]:
    return [static(path) for path in SHELL_STATIC]


def cache_name() -> str:
    """Roll the cache when a shell URL or file body changes."""
    digest = hashlib.sha256()
    for path in SHELL_STATIC:
        digest.update(path.encode())
        digest.update(static(path).encode())
        found = finders.find(path)
        if found:
            digest.update(Path(found).read_bytes())
    return CACHE_PREFIX + digest.hexdigest()[:12]


def manifest_payload() -> dict:
    return {
        'name': 'Baby Tracker',
        'short_name': 'Baby',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#121622',
        'theme_color': '#1f2433',
        'icons': [
            {
                'src': static('icons/icon-192.png'),
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': static('icons/icon-512.png'),
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
        ],
    }


def service_worker_script() -> str:
    """Cache the shell static files only. HTML, JSON, and exports stay network-only."""
    shell = json.dumps(shell_urls())
    prefix = json.dumps(static_prefix())
    cache = json.dumps(cache_name())
    cache_prefix = json.dumps(CACHE_PREFIX)
    return f"""
const CACHE = {cache};
const CACHE_PREFIX = {cache_prefix};
const STATIC_PREFIX = {prefix};
const SHELL = {shell};
self.addEventListener('install', (event) => {{
  event.waitUntil(
    caches.open(CACHE).then((cache) =>
      cache.addAll(SHELL.map((url) => new Request(url, {{ cache: 'reload' }})))
    )
  );
  self.skipWaiting();
}});
self.addEventListener('activate', (event) => {{
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE)
          .map((key) => caches.delete(key))
      )
    ).then(() => self.clients.claim())
  );
}});
self.addEventListener('fetch', (event) => {{
  if (event.request.method !== 'GET') {{
    return;
  }}
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) {{
    return;
  }}
  if (!url.pathname.startsWith(STATIC_PREFIX)) {{
    return;
  }}
  if (SHELL.indexOf(url.pathname) === -1) {{
    return;
  }}
  event.respondWith(
    fetch(event.request)
      .then((response) => (response && response.ok ? response : caches.match(event.request).then((cached) => cached || response)))
      .catch(() => caches.match(event.request))
  );
}});
""".strip()
