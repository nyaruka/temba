from django.db import migrations, models


class Migration(migrations.Migration):
    # Readies uuid2 to replace uuid, so the names are what they'll be once it's renamed: the unique index will become
    # the column's unique constraint, and the validated check lets it be made NOT NULL without a table scan. Needs the
    # backfill in 0238 to have finished.
    #
    # The index is built concurrently and the check added NOT VALID then validated, so neither blocks writes to the
    # table for longer than the brief lock to add the check. Anything left by a failed run is dropped first so this can
    # be rerun.
    atomic = False

    dependencies = [("contacts", "0241_drop_contact_is_active")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=[
                        "DROP INDEX CONCURRENTLY IF EXISTS unique_contact_uuids",
                        "CREATE UNIQUE INDEX CONCURRENTLY unique_contact_uuids ON contacts_contact (uuid2)",
                    ],
                    # migration tests step back over this inside a transaction, so the reverse is a plain drop
                    reverse_sql="DROP INDEX unique_contact_uuids",
                ),
                migrations.RunSQL(
                    sql=[
                        "SET lock_timeout = '5s'",
                        "ALTER TABLE contacts_contact DROP CONSTRAINT IF EXISTS contact_uuid_not_null",
                        "ALTER TABLE contacts_contact ADD CONSTRAINT contact_uuid_not_null "
                        "CHECK (uuid2 IS NOT NULL) NOT VALID",
                        "RESET lock_timeout",
                        "ALTER TABLE contacts_contact VALIDATE CONSTRAINT contact_uuid_not_null",
                    ],
                    reverse_sql="ALTER TABLE contacts_contact DROP CONSTRAINT contact_uuid_not_null",
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="contact",
                    constraint=models.UniqueConstraint(fields=("uuid2",), name="unique_contact_uuids"),
                ),
                migrations.AddConstraint(
                    model_name="contact",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("uuid2__isnull", False)), name="contact_uuid_not_null"
                    ),
                ),
            ],
        ),
    ]
