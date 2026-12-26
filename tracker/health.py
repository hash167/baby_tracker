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
    connect_seconds = max(1, (timeout_ms + 999) // 1000)
    connection = connections['default']
    options = connection.settings_dict.setdefault('OPTIONS', {})
    had_timeout = 'connect_timeout' in options
    previous_timeout = options.get('connect_timeout')
    if connection.vendor == 'postgresql' and (
        not had_timeout or int(previous_timeout) > connect_seconds
    ):
        options['connect_timeout'] = connect_seconds
    try:
        with connection.cursor() as cursor:
            cursor.execute('SET statement_timeout = %s', [timeout_ms])
            cursor.execute('SELECT 1')
            cursor.fetchone()
        if not _SCHEMA_READY:
            with _SCHEMA_LOCK:
                if not _SCHEMA_READY:
                    executor = MigrationExecutor(connection)
                    targets = executor.loader.graph.leaf_nodes()
                    if executor.migration_plan(targets):
                        return False
                    _SCHEMA_READY = True
        return True
    finally:
        if connection.vendor == 'postgresql':
            if had_timeout:
                options['connect_timeout'] = previous_timeout
            else:
                options.pop('connect_timeout', None)
        connection.close()


def database_ready(timeout: float, ping=None) -> bool:
    timeout_ms = max(1, int(timeout * 1000))
    check = ping or (lambda: _ping(timeout_ms))
    if not _PROBE_SLOTS.acquire(blocking=False):
        return False
    done = threading.Event()
    result = [False]

    def runner() -> None:
        try:
            result[0] = bool(check())
        except Exception:
            result[0] = False
        finally:
            done.set()
            _PROBE_SLOTS.release()

    worker = threading.Thread(target=runner, name='readyz-probe', daemon=True)
    worker.start()
    if not done.wait(timeout=timeout + 0.5):
        return False
    return result[0]
