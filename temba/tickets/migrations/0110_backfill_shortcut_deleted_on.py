from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("tickets", "0109_shortcut_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE tickets_shortcut SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
