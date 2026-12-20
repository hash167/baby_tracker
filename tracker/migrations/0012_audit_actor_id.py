"""Store audit actor_id as a required plain id, not a foreign key."""

from django.conf import settings
from django.db import migrations

import tracker.models


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0011_actor_set_null_handler'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE tracker_auditentry '
                        'ALTER COLUMN actor_id SET NOT NULL'
                    ),
                    reverse_sql=(
                        'ALTER TABLE tracker_auditentry '
                        'ALTER COLUMN actor_id DROP NOT NULL'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX IF NOT EXISTS '
                        'tracker_auditentry_actor_id_idx '
                        'ON tracker_auditentry (actor_id)'
                    ),
                    reverse_sql=(
                        'DROP INDEX IF EXISTS tracker_auditentry_actor_id_idx'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveField(
                    model_name='auditentry',
                    name='actor',
                ),
                migrations.AddField(
                    model_name='auditentry',
                    name='actor_id',
                    field=tracker.models._audit_actor_id_field(),
                ),
            ],
        ),
    ]
