"""Installable shell: web app manifest and a static-only service worker."""

from __future__ import annotations

import json

from django.conf import settings
from django.templatetags.static import static

CACHE_NAME = 'shell-static-v1'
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
    """Cache same-origin static files only. HTML, JSON, and exports stay network-only."""
    shell = json.dumps(shell_urls())
    prefix = json.dumps(static_prefix())
    cache_name = json.dumps(CACHE_NAME)
    return f"""
const CACHE = {cache_name};
const STATIC_PREFIX = {prefix};
const SHELL = {shell};
self.addEventListener('install', (event) => {{
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
}});
self.addEventListener('activate', (event) => {{
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))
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
  event.respondWith(
    caches.match(event.request).then((cached) => {{
      if (cached) {{
        return cached;
      }}
      return fetch(event.request).then((response) => {{
        const cacheControl = response.headers.get('Cache-Control') || '';
        const contentType = response.headers.get('Content-Type') || '';
        if (
          !response.ok ||
          cacheControl.includes('no-store') ||
          contentType.includes('text/html') ||
          contentType.includes('application/json')
        ) {{
          return response;
        }}
        const copy = response.clone();
        caches.open(CACHE).then((cache) => cache.put(event.request, copy));
        return response;
      }});
    }})
  );
}});
""".strip()
