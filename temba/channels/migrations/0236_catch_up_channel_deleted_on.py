from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("channels", "0235_channel_android_deleted_on_index")]

    # rows soft deleted while deleted_on was being added, by code that only cleared is_active
    operations = [
        migrations.RunSQL(
            "UPDATE channels_channel SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
