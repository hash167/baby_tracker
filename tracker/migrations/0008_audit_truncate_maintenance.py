"""Allow audit TRUNCATE only when a transaction opts in."""

from django.db import migrations

MAINTENANCE_SQL = """
CREATE OR REPLACE FUNCTION tracker_auditentry_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF current_setting('baby_tracker.allow_audit_truncate', true) = 'on' THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'audit entries are append-only'
        USING ERRCODE = 'check_violation';
END;
$$;

DROP TRIGGER IF EXISTS auditentry_append_only_truncate ON tracker_auditentry;

CREATE TRIGGER auditentry_append_only_truncate
BEFORE TRUNCATE ON tracker_auditentry
FOR EACH STATEMENT
EXECUTE FUNCTION tracker_auditentry_reject_truncate();
"""

RESTORE_SQL = """
DROP TRIGGER IF EXISTS auditentry_append_only_truncate ON tracker_auditentry;

CREATE TRIGGER auditentry_append_only_truncate
BEFORE TRUNCATE ON tracker_auditentry
FOR EACH STATEMENT
EXECUTE FUNCTION tracker_auditentry_append_only();

DROP FUNCTION IF EXISTS tracker_auditentry_reject_truncate();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0007_freeze_event_household'),
    ]

    operations = [
        migrations.RunSQL(MAINTENANCE_SQL, RESTORE_SQL),
    ]
