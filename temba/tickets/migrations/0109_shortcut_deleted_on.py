from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tickets", "0108_drop_topic_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="shortcut", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
