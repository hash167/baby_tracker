"""Store a per-invitation nonce and token hash, never the bearer token."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0018_open_invitation_email_global'),
    ]

    operations = [
        migrations.AddField(
            model_name='invitation',
            name='token_nonce',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='invitation',
            name='token_hash',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
    ]
