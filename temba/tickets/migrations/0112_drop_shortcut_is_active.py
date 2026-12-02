from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("tickets", "0111_remove_shortcut_is_active")]

    # anything that cleared is_active without setting deleted_on is caught up before the column goes
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            """
            UPDATE tickets_shortcut SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
            ALTER TABLE tickets_shortcut DROP COLUMN is_active;
            """
        ),
    ]
