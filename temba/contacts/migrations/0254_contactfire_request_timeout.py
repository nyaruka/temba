from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("contacts", "0253_remove_contactfield_agent_access"),
    ]

    operations = [
        migrations.AlterField(
            model_name="contactfire",
            name="fire_type",
            field=models.CharField(
                choices=[
                    ("E", "Wait Expiration"),
                    ("T", "Wait Timeout"),
                    ("S", "Session Expiration"),
                    ("C", "Campaign Event"),
                    ("K", "Ticket Close"),
                    ("R", "Request Timeout"),
                ],
                max_length=1,
            ),
        ),
    ]
