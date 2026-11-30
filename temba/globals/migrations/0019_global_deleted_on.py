from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("globals", "0018_audit_fields_cleanup")]

    operations = [
        migrations.AddField(model_name="global", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE globals_global SET deleted_on = modified_on WHERE NOT is_active"),
    ]
