from django.db import migrations, models

import temba.utils.uuid

# Swaps in uuid2 as the uuid column. Its unique constraint and not-null check are already in place, so this only
# needs brief locks: dropping the old column also drops its indexes, and the validated check lets SET NOT NULL skip
# scanning the table.
SQL = """
ALTER TABLE contacts_contact DROP COLUMN uuid;
ALTER TABLE contacts_contact RENAME COLUMN uuid2 TO uuid;
ALTER TABLE contacts_contact ALTER COLUMN uuid SET NOT NULL;
ALTER TABLE contacts_contact DROP CONSTRAINT contact_uuid_not_null;
"""


class Migration(migrations.Migration):
    dependencies = [("contacts", "0243_remove_contact_uuid2")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '5s'"),
        migrations.RunSQL(
            "DROP TRIGGER temba_contact_sync_uuid2 ON contacts_contact; DROP FUNCTION temba_contact_sync_uuid2();"
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL(SQL)],
            state_operations=[
                migrations.AlterField(
                    model_name="contact",
                    name="uuid",
                    field=models.UUIDField(default=temba.utils.uuid.uuid4, unique=True),
                ),
            ],
        ),
    ]
