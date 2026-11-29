from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0005_one_open_sleep'),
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
                    ('growth', 'growth'),
                    ('medical', 'medical'),
                    ('unknown', 'unknown'),
                ],
                default='event',
                max_length=16,
            ),
        ),
    ]
