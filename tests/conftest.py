"""Pytest hooks for the PostgreSQL test database."""

from __future__ import annotations

import pytest

TRUNCATE_TRIGGER = 'auditentry_append_only_truncate'


def _set_audit_truncate_trigger(*, enabled: bool) -> None:
    """Django flushes transactional tests with TRUNCATE.

    The append-only trigger rejects that statement, so the flush path
    disables it and turns it back on afterwards. Application SQL still
    hits the enabled trigger.
    """
    from django.db import connection

    if connection.vendor != 'postgresql':
        return
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM pg_trigger
            WHERE tgname = %s
              AND tgrelid = 'tracker_auditentry'::regclass
            """,
            [TRUNCATE_TRIGGER],
        )
        if cursor.fetchone() is None:
            return
        if enabled:
            cursor.execute(
                'ALTER TABLE tracker_auditentry '
                'ENABLE TRIGGER auditentry_append_only_truncate'
            )
        else:
            cursor.execute(
                'ALTER TABLE tracker_auditentry '
                'DISABLE TRIGGER auditentry_append_only_truncate'
            )


@pytest.fixture(scope='session', autouse=True)
def _flush_with_audit_truncate_guard(django_db_setup, django_db_blocker):
    from django.db import connection

    original = connection.ops.execute_sql_flush

    def execute_sql_flush(sql_list):
        with django_db_blocker.unblock():
            _set_audit_truncate_trigger(enabled=False)
        try:
            original(sql_list)
        finally:
            with django_db_blocker.unblock():
                _set_audit_truncate_trigger(enabled=True)

    connection.ops.execute_sql_flush = execute_sql_flush
    yield
    connection.ops.execute_sql_flush = original
