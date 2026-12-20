"""Database helpers for tracker maintenance."""

from __future__ import annotations

from contextlib import contextmanager

from django.db import connection, transaction

AUDIT_TRUNCATE_GUC = 'baby_tracker.allow_audit_truncate'


@contextmanager
def allow_audit_truncate():
    """Allow TRUNCATE on tracker_auditentry for the current transaction.

    UPDATE and DELETE stay blocked. Django flush and other full resets must
    run inside this helper. The PostgreSQL setting is transaction-local, so
    it ends when the surrounding transaction ends.
    """
    if connection.vendor != 'postgresql':
        yield
        return
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL baby_tracker.allow_audit_truncate = 'on'")
        yield
