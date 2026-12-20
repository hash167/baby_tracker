"""Reject changes to BabyProfile.household_id at the database level."""

from django.db import migrations

FREEZE_SQL = """
CREATE OR REPLACE FUNCTION tracker_baby_household_frozen()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.household_id IS DISTINCT FROM OLD.household_id THEN
        RAISE EXCEPTION 'baby household cannot be changed'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER baby_household_frozen
BEFORE UPDATE OF household_id ON tracker_babyprofile
FOR EACH ROW
EXECUTE FUNCTION tracker_baby_household_frozen();
"""

UNFREEZE_SQL = """
DROP TRIGGER IF EXISTS baby_household_frozen ON tracker_babyprofile;
DROP FUNCTION IF EXISTS tracker_baby_household_frozen();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0001_household_baby_event_audit'),
    ]

    operations = [
        migrations.RunSQL(FREEZE_SQL, UNFREEZE_SQL),
    ]
