"""Allow a null audit actor for system expiry cleanup."""

from django.db import migrations

import tracker.models


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0018_open_invitation_email_global'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE tracker_auditentry '
                        'ALTER COLUMN actor_id DROP NOT NULL'
                    ),
                    reverse_sql=(
                        'ALTER TABLE tracker_auditentry '
                        'ALTER COLUMN actor_id SET NOT NULL'
                    ),
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name='auditentry',
                    name='actor_id',
                    field=tracker.models._audit_actor_id_field(null=True),
                ),
            ],
        ),
    ]
