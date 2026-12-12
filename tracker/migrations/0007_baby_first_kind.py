from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the Baby First choice. Reverse restores the previous choice list.

    Existing rows keep their stored kind. PostgreSQL does not constrain the
    column to the choice list, so reversing this migration does not rewrite
    or drop `baby_first` values.
    """

    dependencies = [
        ('tracker', '0006_solids_kind'),
    ]

    operations = [
        migrations.AlterField(
            model_name='event',
            name='kind',
            field=models.CharField(
                choices=[
                    ('event', 'event'),
                    ('diaper', 'diaper'),
                    ('feed', 'feed'),
                    ('bottle', 'bottle'),
                    ('pump', 'pump'),
                    ('sleep', 'sleep'),
                    ('solids', 'Solids'),
                    ('baby_first', 'Baby First'),
                    ('growth', 'growth'),
                    ('medical', 'medical'),
                    ('unknown', 'unknown'),
                ],
                default='event',
                max_length=16,
            ),
        ),
    ]
