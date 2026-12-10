from django.db import migrations

# the previous release only writes agent_access, so rows it changes while this one rolls out are caught up again
# before agent_access is dropped
SQL = "UPDATE contacts_contactfield SET operator_access = agent_access WHERE operator_access != agent_access"


class Migration(migrations.Migration):
    dependencies = [("contacts", "0250_add_contactfield_operator_access")]

    operations = [migrations.RunSQL(SQL, migrations.RunSQL.noop)]
