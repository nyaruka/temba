from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("tickets", "0107_remove_topic_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL(
            """
            UPDATE tickets_topic SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE tickets_topic DROP COLUMN is_active;
            """
        )
    ]
