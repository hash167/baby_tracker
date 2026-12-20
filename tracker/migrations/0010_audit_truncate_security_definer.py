"""Gate audit TRUNCATE behind a SECURITY DEFINER maintenance function."""

from django.db import migrations

MAINTENANCE_SQL = """
CREATE OR REPLACE FUNCTION tracker_auditentry_reject_truncate()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit entries are append-only'
        USING ERRCODE = 'check_violation';
END;
$$;

CREATE OR REPLACE FUNCTION tracker_truncate_auditentry()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
    ALTER TABLE public.tracker_auditentry
        DISABLE TRIGGER auditentry_append_only_truncate;
    TRUNCATE public.tracker_auditentry;
    PERFORM setval('public.tracker_auditentry_seq', 1, false);
    ALTER TABLE public.tracker_auditentry
        ENABLE TRIGGER auditentry_append_only_truncate;
END;
$$;

CREATE OR REPLACE FUNCTION tracker_disable_audit_truncate_guard()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
    ALTER TABLE public.tracker_auditentry
        DISABLE TRIGGER auditentry_append_only_truncate;
END;
$$;

CREATE OR REPLACE FUNCTION tracker_enable_audit_truncate_guard()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
    ALTER TABLE public.tracker_auditentry
        ENABLE TRIGGER auditentry_append_only_truncate;
END;
$$;

REVOKE ALL ON FUNCTION tracker_truncate_auditentry() FROM PUBLIC;
REVOKE ALL ON FUNCTION tracker_disable_audit_truncate_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION tracker_enable_audit_truncate_guard() FROM PUBLIC;
"""

RESTORE_SQL = """
DROP FUNCTION IF EXISTS tracker_truncate_auditentry();
DROP FUNCTION IF EXISTS tracker_disable_audit_truncate_guard();
DROP FUNCTION IF EXISTS tracker_enable_audit_truncate_guard();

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
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0009_user_delete_keeps_audit'),
    ]

    operations = [
        migrations.RunSQL(MAINTENANCE_SQL, RESTORE_SQL),
    ]
