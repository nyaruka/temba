from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("flows", "0429_drop_request_logs")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="flow", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
