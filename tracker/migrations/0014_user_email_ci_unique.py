"""Reject two accounts whose emails differ only by case."""

from django.conf import settings
from django.db import migrations


def _user_table(apps, schema_editor):
    app_label, model_name = settings.AUTH_USER_MODEL.split('.')
    user_model = apps.get_model(app_label, model_name)
    return schema_editor.quote_name(user_model._meta.db_table)


def create_email_index(apps, schema_editor):
    table = _user_table(apps, schema_editor)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            f'SELECT LOWER(email), id FROM {table} '  # nosec B608
            "WHERE email <> '' ORDER BY LOWER(email), id"
        )
        grouped = {}
        for email, user_id in cursor.fetchall():
            grouped.setdefault(email, []).append(user_id)
    duplicates = {email: ids for email, ids in grouped.items() if len(ids) > 1}
    if duplicates:
        details = '; '.join(
            f'{email}: user ids {ids}' for email, ids in duplicates.items()
        )
        raise RuntimeError(
            'Cannot create the case-insensitive email index because these '
            f'emails are duplicated: {details}'
        )
    schema_editor.execute(
        'CREATE UNIQUE INDEX auth_user_email_ci_uniq '
        f'ON {table} (LOWER(email)) '
        "WHERE email <> '';"
    )


def drop_email_index(apps, schema_editor):
    schema_editor.execute('DROP INDEX IF EXISTS auth_user_email_ci_uniq;')


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0013_accounts'),
    ]

    operations = [
        migrations.RunPython(create_email_index, drop_email_index),
    ]
