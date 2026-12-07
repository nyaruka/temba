from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0086_drop_campaign_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="campaignevent", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
