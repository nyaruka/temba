from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tickets", "0105_backfill_ticket_tallies")]

    operations = [
        migrations.AddField(model_name="topic", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE tickets_topic SET deleted_on = modified_on WHERE NOT is_active"),
    ]
