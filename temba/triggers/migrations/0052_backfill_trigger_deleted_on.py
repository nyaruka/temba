from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("triggers", "0051_trigger_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE triggers_trigger SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
