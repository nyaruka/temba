from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("msgs", "0336_add_msgsegment_log_uuids")]

    operations = [
        migrations.AddField(model_name="label", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE msgs_label SET deleted_on = modified_on WHERE NOT is_active"),
    ]
