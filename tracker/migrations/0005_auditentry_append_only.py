"""Reject UPDATE and DELETE on audit history at the database level."""

from django.db import migrations

APPEND_ONLY_SQL = """
CREATE OR REPLACE FUNCTION tracker_auditentry_append_only()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit entries are append-only'
        USING ERRCODE = 'check_violation';
END;
$$;

CREATE TRIGGER auditentry_append_only
BEFORE UPDATE OR DELETE ON tracker_auditentry
FOR EACH ROW
EXECUTE FUNCTION tracker_auditentry_append_only();
"""

DROP_SQL = """
DROP TRIGGER IF EXISTS auditentry_append_only ON tracker_auditentry;
DROP FUNCTION IF EXISTS tracker_auditentry_append_only();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0004_audit_seq_and_history_index'),
    ]

    operations = [
        migrations.RunSQL(APPEND_ONLY_SQL, DROP_SQL),
    ]
