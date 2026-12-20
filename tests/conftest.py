"""Pytest hooks for the PostgreSQL test database."""

from __future__ import annotations

import pytest


@pytest.fixture(scope='session', autouse=True)
def _flush_with_audit_truncate_guard(django_db_setup, django_db_blocker):
    from django.db import connection

    from tracker.db import allow_audit_truncate

    original = connection.ops.execute_sql_flush

    def execute_sql_flush(sql_list):
        with django_db_blocker.unblock():
            with allow_audit_truncate():
                original(sql_list)

    connection.ops.execute_sql_flush = execute_sql_flush
    yield
    connection.ops.execute_sql_flush = original
