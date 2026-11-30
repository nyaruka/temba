from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0083_audit_fields_cleanup")]

    operations = [
        migrations.AddField(model_name="campaign", name="deleted_on", field=models.DateTimeField(null=True)),
        migrations.RunSQL("UPDATE campaigns_campaign SET deleted_on = modified_on WHERE NOT is_active"),
    ]
