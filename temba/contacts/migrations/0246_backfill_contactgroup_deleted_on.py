from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("contacts", "0245_contactgroup_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE contacts_contactgroup SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
