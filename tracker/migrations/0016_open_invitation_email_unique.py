"""Allow only one open invitation per household email, ignoring case."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0015_invitation_revoked_at'),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                'CREATE UNIQUE INDEX invite_open_household_email_ci '
                'ON tracker_invitation (household_id, LOWER(email)) '
                'WHERE accepted_at IS NULL AND revoked_at IS NULL;'
            ),
            reverse_sql='DROP INDEX IF EXISTS invite_open_household_email_ci;',
        ),
    ]
