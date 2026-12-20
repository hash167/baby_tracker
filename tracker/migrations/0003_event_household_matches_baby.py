"""Keep Event.household_id equal to the baby's household."""

from django.db import migrations

MATCH_SQL = """
CREATE OR REPLACE FUNCTION tracker_event_household_matches_baby()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM tracker_babyprofile
        WHERE id = NEW.baby_id
          AND household_id = NEW.household_id
    ) THEN
        RAISE EXCEPTION 'event household must match the baby household'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER event_household_matches_baby
BEFORE INSERT OR UPDATE OF baby_id, household_id ON tracker_event
FOR EACH ROW
EXECUTE FUNCTION tracker_event_household_matches_baby();
"""

UNMATCH_SQL = """
DROP TRIGGER IF EXISTS event_household_matches_baby ON tracker_event;
DROP FUNCTION IF EXISTS tracker_event_household_matches_baby();
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0002_freeze_baby_household'),
    ]

    operations = [
        migrations.RunSQL(MATCH_SQL, UNMATCH_SQL),
    ]
