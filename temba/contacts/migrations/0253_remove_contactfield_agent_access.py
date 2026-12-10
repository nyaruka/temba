from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("contacts", "0252_catch_up_contactfield_operator_access")]

    # agent_access is only removed from the model state, with a database default so the previous release can still
    # insert rows
    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="contactfield", name="agent_access")],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE contacts_contactfield ALTER COLUMN agent_access SET DEFAULT 'V'",
                    migrations.RunSQL.noop,
                )
            ],
        ),
    ]
