from django.db import migrations

# anything that cleared is_active without setting deleted_on is caught up before the column goes, which also drops the
# old partial indexes on it
SQL = """
UPDATE msgs_broadcast SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
ALTER TABLE msgs_broadcast DROP COLUMN is_active;
"""


class Migration(migrations.Migration):
    dependencies = [("msgs", "0343_remove_broadcast_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(SQL),
    ]
