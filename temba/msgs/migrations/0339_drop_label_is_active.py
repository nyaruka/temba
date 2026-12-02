from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("msgs", "0338_remove_label_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE msgs_label SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE msgs_label DROP COLUMN is_active;
            """
        )
    ]
