"""Reject two accounts whose emails differ only by case."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0013_accounts'),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                'CREATE UNIQUE INDEX auth_user_email_ci_uniq '
                'ON auth_user (LOWER(email)) '
                "WHERE email <> '';"
            ),
            reverse_sql='DROP INDEX IF EXISTS auth_user_email_ci_uniq;',
        ),
    ]
