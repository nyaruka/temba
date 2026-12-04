from django.db import migrations

# anything that cleared is_active without setting deleted_on is caught up before the column goes
SQL = """
UPDATE flows_flow SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
ALTER TABLE flows_flow DROP COLUMN is_active;
"""

# only so that migration tests can step back over this
REVERSE_SQL = "ALTER TABLE flows_flow ADD COLUMN is_active boolean NOT NULL DEFAULT TRUE"


class Migration(migrations.Migration):
    dependencies = [("flows", "0433_remove_flow_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, REVERSE_SQL),
    ]
