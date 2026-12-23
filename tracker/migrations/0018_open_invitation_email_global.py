"""Allow only one open invitation per email across households.

Postgres cannot put now() in a partial index predicate, so expired rows
still match accepted_at IS NULL AND revoked_at IS NULL. Application code
closes those expired invites before a new invite reuses the email.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0017_accountcontrol_disabled_by_membership'),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                'DROP INDEX IF EXISTS invite_open_household_email_ci;'
                'CREATE UNIQUE INDEX invite_open_email_ci '
                'ON tracker_invitation (LOWER(email)) '
                'WHERE accepted_at IS NULL AND revoked_at IS NULL;'
            ),
            reverse_sql=(
                'DROP INDEX IF EXISTS invite_open_email_ci;'
                'CREATE UNIQUE INDEX invite_open_household_email_ci '
                'ON tracker_invitation (household_id, LOWER(email)) '
                'WHERE accepted_at IS NULL AND revoked_at IS NULL;'
            ),
        ),
    ]
