from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("channels", "0233_channel_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE channels_channel SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
