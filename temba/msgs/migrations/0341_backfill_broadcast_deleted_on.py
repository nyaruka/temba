from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("msgs", "0340_broadcast_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE msgs_broadcast SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
