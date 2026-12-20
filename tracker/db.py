"""Database helpers for tracker maintenance."""

from __future__ import annotations

from contextlib import contextmanager

from django.db import connection, transaction

AUDIT_TRUNCATE_GUC = 'baby_tracker.allow_audit_truncate'


def _current_audit_truncate_setting():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('baby_tracker.allow_audit_truncate', true)"
        )
        return cursor.fetchone()[0]


def _set_audit_truncate(value):
    # SET LOCAL does not accept bound parameters. Only the two known values
    # are written, so a previous setting cannot become SQL.
    with connection.cursor() as cursor:
        if value == 'on':
            cursor.execute("SET LOCAL baby_tracker.allow_audit_truncate = 'on'")
        else:
            cursor.execute("SET LOCAL baby_tracker.allow_audit_truncate = 'off'")


@contextmanager
def allow_audit_truncate():
    """Allow TRUNCATE on tracker_auditentry until this helper exits.

    UPDATE and DELETE stay blocked. Django flush and other full resets must
    run inside this helper. The opt-in is restored on exit, including when
    the caller is already inside a transaction.
    """
    if connection.vendor != 'postgresql':
        yield
        return
    with transaction.atomic():
        previous = _current_audit_truncate_setting()
        _set_audit_truncate('on')
        try:
            yield
        finally:
            # A failed statement aborts the savepoint. PostgreSQL then rolls
            # SET LOCAL back with that savepoint, and a restore query would
            # fail on the aborted connection.
            if not connection.needs_rollback:
                _set_audit_truncate(previous if previous else 'off')
