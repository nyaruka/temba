from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("globals", "0020_remove_global_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE globals_global SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE globals_global DROP COLUMN is_active;
            """
        )
    ]
