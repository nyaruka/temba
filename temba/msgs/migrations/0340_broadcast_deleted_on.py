from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("msgs", "0339_drop_label_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="broadcast", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
