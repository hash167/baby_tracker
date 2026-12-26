"""Process and database probes.

`/healthz` does not touch PostgreSQL. `/readyz` checks PostgreSQL connectivity
and verifies that all expected migrations are applied using a bounded daemon
probe so hung connections cannot leak worker threads.
"""

from __future__ import annotations

import threading

from django.conf import settings
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.http import HttpResponse

_PROBE_SLOTS = threading.Semaphore(2)
_SCHEMA_READY = False
_SCHEMA_LOCK = threading.Lock()


def healthz(_request):
    return HttpResponse('ok', content_type='text/plain')


def readyz(_request):
    timeout = float(settings.READY_TIMEOUT_SECONDS)
    if database_ready(timeout):
        return HttpResponse('ok', content_type='text/plain')
    return HttpResponse('unavailable', status=503, content_type='text/plain')


def _ping(timeout_ms: int) -> bool:
    global _SCHEMA_READY
    bounded_ms = max(1, int(timeout_ms))
    connect_seconds = max(1, (bounded_ms + 999) // 1000)
    default_conn = connections['default']
    probe_options = dict(default_conn.settings_dict.get('OPTIONS') or {})
    if default_conn.vendor == 'postgresql':
        existing = probe_options.get('connect_timeout')
        if existing is None or int(existing) > connect_seconds:
            probe_options['connect_timeout'] = connect_seconds
    probe_settings = {
        **default_conn.settings_dict,
        'CONN_MAX_AGE': 0,
        'OPTIONS': probe_options,
    }
    probe = default_conn.__class__(probe_settings, alias=default_conn.alias)
    try:
        with probe.cursor() as cursor:
            if probe.vendor == 'postgresql':
                cursor.execute(
                    "SELECT set_config('statement_timeout', %s, false)",
                    [f'{bounded_ms}ms'],
                )
            cursor.execute('SELECT 1')
            cursor.fetchone()
        if not _SCHEMA_READY:
            with _SCHEMA_LOCK:
                if not _SCHEMA_READY:
                    executor = MigrationExecutor(probe)
                    targets = executor.loader.graph.leaf_nodes()
                    if executor.migration_plan(targets):
                        return False
                    _SCHEMA_READY = True
        return True
    finally:
        probe.close()


def database_ready(timeout: float, ping=None) -> bool:
    timeout_ms = max(1, int(timeout * 1000))
    check = ping or (lambda: _ping(timeout_ms))
    if not _PROBE_SLOTS.acquire(blocking=False):
        return False
    done = threading.Event()
    result = [False]
    slot_lock = threading.Lock()
    slot_released = False

    def release_slot() -> None:
        nonlocal slot_released
        with slot_lock:
            if not slot_released:
                slot_released = True
                _PROBE_SLOTS.release()

    def runner() -> None:
        try:
            result[0] = bool(check())
        except Exception:
            result[0] = False
        finally:
            done.set()
            release_slot()

    worker = threading.Thread(target=runner, name='readyz-probe', daemon=True)
    worker.start()
    if not done.wait(timeout=timeout + 0.5):
        release_slot()
        return False
    return result[0]
