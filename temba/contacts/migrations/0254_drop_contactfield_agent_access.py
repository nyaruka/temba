from django.db import migrations

SQL = "ALTER TABLE contacts_contactfield DROP COLUMN agent_access"

# only so that migration tests can step back over this
REVERSE_SQL = "ALTER TABLE contacts_contactfield ADD COLUMN agent_access varchar(1) NOT NULL DEFAULT 'V'"


class Migration(migrations.Migration):
    dependencies = [("contacts", "0253_remove_contactfield_agent_access")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.RunSQL(SQL, REVERSE_SQL),
    ]
