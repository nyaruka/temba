from django.db import migrations

# rows changed by the previous release while operator_access was being added, by code that only wrote agent_access
SQL = "UPDATE contacts_contactfield SET operator_access = agent_access WHERE operator_access != agent_access"


class Migration(migrations.Migration):
    dependencies = [("contacts", "0251_backfill_contactfield_operator_access")]

    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
