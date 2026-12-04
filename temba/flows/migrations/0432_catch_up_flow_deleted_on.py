from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("flows", "0431_backfill_flow_deleted_on")]

    # rows soft deleted while deleted_on was being added, by code that only cleared is_active
    operations = [
        migrations.RunSQL("UPDATE flows_flow SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL")
    ]
