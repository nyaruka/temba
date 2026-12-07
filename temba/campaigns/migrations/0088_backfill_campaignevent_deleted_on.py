from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0087_campaignevent_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE campaigns_campaignevent SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
