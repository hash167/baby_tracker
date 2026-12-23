"""Remember whether membership deactivation disabled the Django user."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('tracker', '0016_open_invitation_email_unique'),
    ]

    operations = [
        migrations.AddField(
            model_name='accountcontrol',
            name='disabled_by_membership',
            field=models.BooleanField(default=False),
        ),
    ]
