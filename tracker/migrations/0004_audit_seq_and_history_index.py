"""Add a monotonic audit sequence and order history by it."""

from django.db import migrations, models


def backfill_seq(apps, schema_editor):
    # Raw SQL: the historical manager rejects queryset.update().
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            WITH ordered AS (
                SELECT id, row_number() OVER (ORDER BY at, id) AS seq
                FROM tracker_auditentry
            )
            UPDATE tracker_auditentry AS entry
            SET seq = ordered.seq
            FROM ordered
            WHERE entry.id = ordered.id
            """
        )
        cursor.execute(
            """
            SELECT setval(
                'tracker_auditentry_seq',
                COALESCE((SELECT MAX(seq) FROM tracker_auditentry), 1),
                EXISTS (SELECT 1 FROM tracker_auditentry)
            )
            """
        )


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0003_event_household_matches_baby'),
    ]

    operations = [
        migrations.RunSQL(
            'CREATE SEQUENCE tracker_auditentry_seq',
            'DROP SEQUENCE tracker_auditentry_seq',
        ),
        migrations.AddField(
            model_name='auditentry',
            name='seq',
            field=models.BigIntegerField(editable=False, null=True),
        ),
        migrations.RunPython(backfill_seq, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='auditentry',
            name='seq',
            field=models.BigIntegerField(editable=False, unique=True),
        ),
        migrations.RemoveIndex(
            model_name='auditentry',
            name='audit_record_at_idx',
        ),
        migrations.AddIndex(
            model_name='auditentry',
            index=models.Index(
                fields=['content_type', 'object_id', 'seq'],
                name='audit_record_seq_idx',
            ),
        ),
    ]
