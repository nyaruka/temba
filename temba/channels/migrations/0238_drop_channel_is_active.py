from django.db import migrations

# anything that cleared is_active without setting deleted_on is caught up before the column goes, which also drops
# the old partial index on it
SQL = """
UPDATE channels_channel SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
ALTER TABLE channels_channel DROP COLUMN is_active;
"""

# only so that migration tests can step back over this
REVERSE_SQL = "ALTER TABLE channels_channel ADD COLUMN is_active boolean NOT NULL DEFAULT TRUE"


class Migration(migrations.Migration):
    dependencies = [("channels", "0237_remove_channel_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, REVERSE_SQL),
    ]
