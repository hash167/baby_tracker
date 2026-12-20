"""Reject changes to Event.household_id after the event is created."""

from django.db import migrations

FREEZE_SQL = """
CREATE OR REPLACE FUNCTION tracker_event_household_frozen()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.household_id IS DISTINCT FROM OLD.household_id THEN
        RAISE EXCEPTION 'event household cannot be changed'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER event_household_frozen
BEFORE UPDATE OF household_id ON tracker_event
FOR EACH ROW
EXECUTE FUNCTION tracker_event_household_frozen();
"""

UNFREEZE_SQL = """
DROP TRIGGER IF EXISTS event_household_frozen ON tracker_event;
DROP FUNCTION IF EXISTS tracker_event_household_frozen();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0006_auditentry_reject_truncate'),
    ]

    operations = [
        migrations.RunSQL(FREEZE_SQL, UNFREEZE_SQL),
    ]
