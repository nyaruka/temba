from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("flows", "0430_flow_deleted_on")]

    operations = [
        migrations.RunSQL("UPDATE flows_flow SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL")
    ]
