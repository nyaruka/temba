from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("channels", "0232_delete_syncevent")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="channel", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
