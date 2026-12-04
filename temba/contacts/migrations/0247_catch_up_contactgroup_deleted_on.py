from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("contacts", "0246_backfill_contactgroup_deleted_on")]

    # rows soft deleted while deleted_on was being added, by code that only cleared is_active
    operations = [
        migrations.RunSQL(
            "UPDATE contacts_contactgroup SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
