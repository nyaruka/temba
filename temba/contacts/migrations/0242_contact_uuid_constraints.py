from django.db import migrations, models


class Migration(migrations.Migration):
    # Readies uuid2 to replace uuid, so the names are what they'll be once it's renamed: the unique index will become
    # the column's unique constraint, and the validated check lets it be made NOT NULL without a table scan. Needs the
    # backfill in 0238 to have finished.
    #
    # The unique index is built concurrently and then attached as the constraint, and the check is added NOT VALID then
    # validated, so writes are only blocked for the brief locks to add each one. Anything left by a failed run is
    # dropped first so this can be rerun.
    atomic = False

    dependencies = [("contacts", "0241_drop_contact_is_active")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=[
                        "SET lock_timeout = '5s'",
                        "ALTER TABLE contacts_contact DROP CONSTRAINT IF EXISTS contact_uuid_not_null",
                        "ALTER TABLE contacts_contact DROP CONSTRAINT IF EXISTS unique_contact_uuids",
                        "RESET lock_timeout",
                        "DROP INDEX CONCURRENTLY IF EXISTS unique_contact_uuids",
                        "CREATE UNIQUE INDEX CONCURRENTLY unique_contact_uuids ON contacts_contact (uuid2)",
                        "SET lock_timeout = '5s'",
                        "ALTER TABLE contacts_contact ADD CONSTRAINT unique_contact_uuids UNIQUE USING INDEX unique_contact_uuids",
                        "ALTER TABLE contacts_contact ADD CONSTRAINT contact_uuid_not_null "
                        "CHECK (uuid2 IS NOT NULL) NOT VALID",
                        "RESET lock_timeout",
                        "ALTER TABLE contacts_contact VALIDATE CONSTRAINT contact_uuid_not_null",
                    ],
                    # migration tests step back over this inside a transaction, so the reverse can't drop concurrently
                    reverse_sql=[
                        "ALTER TABLE contacts_contact DROP CONSTRAINT contact_uuid_not_null",
                        "ALTER TABLE contacts_contact DROP CONSTRAINT unique_contact_uuids",
                    ],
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
