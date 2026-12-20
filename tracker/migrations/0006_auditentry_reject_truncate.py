"""Reject TRUNCATE on audit history. Row triggers do not run for TRUNCATE."""

from django.db import migrations

TRUNCATE_SQL = """
CREATE TRIGGER auditentry_append_only_truncate
BEFORE TRUNCATE ON tracker_auditentry
FOR EACH STATEMENT
EXECUTE FUNCTION tracker_auditentry_append_only();
"""

DROP_SQL = """
DROP TRIGGER IF EXISTS auditentry_append_only_truncate ON tracker_auditentry;
"""


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0005_auditentry_append_only'),
    ]

    operations = [
        migrations.RunSQL(TRUNCATE_SQL, DROP_SQL),
    ]
