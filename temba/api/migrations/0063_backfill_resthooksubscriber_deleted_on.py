from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0062_resthooksubscriber_deleted_on")]

    operations = [
        migrations.RunSQL(
            "UPDATE api_resthooksubscriber SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL"
        )
    ]
