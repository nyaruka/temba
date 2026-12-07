from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("triggers", "0050_audit_fields_cleanup")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.AddField(model_name="trigger", name="deleted_on", field=models.DateTimeField(null=True)),
    ]
