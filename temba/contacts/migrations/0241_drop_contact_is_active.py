from django.db import migrations

# anything that cleared is_active without setting deleted_on is caught up before the column goes, which also drops the
# old partial indexes on it
SQL = """
UPDATE contacts_contact SET deleted_on = modified_on WHERE NOT is_active AND deleted_on IS NULL;
ALTER TABLE contacts_contact DROP COLUMN is_active;
"""

# only so that migration tests can step back over this
REVERSE_SQL = "ALTER TABLE contacts_contact ADD COLUMN is_active boolean NOT NULL DEFAULT TRUE"


class Migration(migrations.Migration):
    dependencies = [("contacts", "0240_remove_contact_is_active")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, REVERSE_SQL),
    ]
