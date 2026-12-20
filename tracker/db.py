"""Database helpers for tracker maintenance and flush."""

from __future__ import annotations

from django.db import connection, transaction
from django.db.backends.signals import connection_created

TRUNCATE_AUDIT_SQL = 'SELECT tracker_truncate_auditentry()'
DISABLE_AUDIT_TRUNCATE_SQL = 'SELECT tracker_disable_audit_truncate_guard()'
ENABLE_AUDIT_TRUNCATE_SQL = 'SELECT tracker_enable_audit_truncate_guard()'


def truncate_audit_history(using=None):
    """Empty audit history through the maintenance function.

    Direct TRUNCATE stays blocked. UPDATE and DELETE stay blocked.
    """
    db = connection if using is None else using
    with db.cursor() as cursor:
        cursor.execute(TRUNCATE_AUDIT_SQL)


def _patch_flush(connection, **kwargs):
    if connection.vendor != 'postgresql':
        return
    ops = connection.ops
    if getattr(ops, '_tracker_flush_patched', False):
        return
    original = ops.execute_sql_flush

    def execute_sql_flush(sql_list):
        # django_content_type cannot be truncated while tracker_auditentry
        # still references it, so flush must truncate audit in the same
        # statement. The guard is disabled only for that statement.
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute(DISABLE_AUDIT_TRUNCATE_SQL)
            try:
                original(sql_list)
            finally:
                if not connection.needs_rollback:
                    with connection.cursor() as cursor:
                        cursor.execute(ENABLE_AUDIT_TRUNCATE_SQL)

    ops.execute_sql_flush = execute_sql_flush
    ops._tracker_flush_patched = True


def install_flush_hook():
    """Make Django flush clear audit history through the maintenance functions."""
    connection_created.connect(
        _patch_flush,
        dispatch_uid='tracker_audit_flush',
    )
    from django.db import connections

    for alias in connections:
        _patch_flush(connections[alias])
