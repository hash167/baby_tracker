"""Wait for PostgreSQL, take a cluster-wide advisory lock, then migrate.

Used by the Kubernetes migrate Job so concurrent runs do not race schema
changes. The lock is held in PostgreSQL, not on a local /tmp file.
The container entrypoint does not call this script.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import django
from django.core.management import call_command
from django.db import connection
from django.db.utils import OperationalError

# Stable key for baby_tracker schema migrations across replicas.
MIGRATE_LOCK_KEY = 0xBA87_7A6B
READY_TIMEOUT = int(os.environ.get('POSTGRES_READY_TIMEOUT', '60'))
READY_INTERVAL = float(os.environ.get('POSTGRES_READY_INTERVAL', '1'))


def wait_for_database() -> None:
    deadline = time.monotonic() + READY_TIMEOUT
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            connection.ensure_connection()
            return
        except OperationalError as exc:
            last_error = exc
            connection.close()
            time.sleep(READY_INTERVAL)
    kind = type(last_error).__name__ if last_error else 'timeout'
    raise SystemExit(f'PostgreSQL not ready after {READY_TIMEOUT}s ({kind})')


def _ensure_project_root() -> None:
    """Make `config` importable when this file is run by path.

    `python /app/docker/migrate.py` puts `/app/docker` on `sys.path`, not `/app`.
    The Kubernetes Job uses that command and does not set PYTHONPATH.
    """
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


def main() -> int:
    _ensure_project_root()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.production')
    django.setup()
    wait_for_database()

    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_lock(%s)', [MIGRATE_LOCK_KEY])
    try:
        call_command('migrate', interactive=False, verbosity=1)
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [MIGRATE_LOCK_KEY])
        connection.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
