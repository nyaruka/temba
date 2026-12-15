from django.contrib.postgres.fields import ArrayField
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("triggers", "0055_scheduled_trigger_has_schedule"),
    ]

    operations = [
        migrations.AlterField(
            model_name="trigger",
            name="keywords",
            field=ArrayField(base_field=models.CharField(max_length=128), null=True, size=None),
        ),
        migrations.AlterField(
            model_name="trigger",
            name="match_type",
            field=models.CharField(
                choices=[
                    ("O", "Message contains only the keyword"),
                    ("F", "Message starts with the keyword"),
                    ("P", "Message contains the phrase"),
                ],
                max_length=1,
                null=True,
            ),
        ),
    ]
