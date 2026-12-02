from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0060_remove_resthook_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE api_resthook SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE api_resthook DROP COLUMN is_active;
            """
        )
    ]
