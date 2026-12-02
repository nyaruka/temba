from django.db import migrations, models


class Migration(migrations.Migration):
    # Readies uuid2 to replace uuid: the unique index will become the column's unique constraint, and a validated
    # check lets it be made NOT NULL without a table scan. Needs the backfill in 0238 to have finished.
    #
    # The index is built concurrently and the check added NOT VALID then validated, so neither blocks writes to the
    # table for longer than the brief lock to add the check. Anything left by a failed run is dropped first so this can
    # be rerun. Installations large enough to care can run these ahead of the deploy and fake this
    # migration:
    #
    #   CREATE UNIQUE INDEX CONCURRENTLY contacts_contact_uuid2_unique ON contacts_contact (uuid2);
    #   ALTER TABLE contacts_contact ADD CONSTRAINT contacts_contact_uuid2_not_null CHECK (uuid2 IS NOT NULL) NOT VALID;
    #   ALTER TABLE contacts_contact VALIDATE CONSTRAINT contacts_contact_uuid2_not_null;
    #
    atomic = False

    dependencies = [("contacts", "0238_backfill_contact_uuid2_and_deleted_on")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=[
                        "DROP INDEX CONCURRENTLY IF EXISTS contacts_contact_uuid2_unique",
                        "CREATE UNIQUE INDEX CONCURRENTLY contacts_contact_uuid2_unique ON contacts_contact (uuid2)",
                    ],
                    # migration tests unapply this inside a transaction, where a concurrent drop isn't allowed
                    reverse_sql="DROP INDEX contacts_contact_uuid2_unique",
                ),
                migrations.RunSQL(
                    sql=[
                        "SET lock_timeout = '5s'",
                        "ALTER TABLE contacts_contact DROP CONSTRAINT IF EXISTS contacts_contact_uuid2_not_null",
                        "ALTER TABLE contacts_contact ADD CONSTRAINT contacts_contact_uuid2_not_null "
                        "CHECK (uuid2 IS NOT NULL) NOT VALID",
                        "RESET lock_timeout",
                        "ALTER TABLE contacts_contact VALIDATE CONSTRAINT contacts_contact_uuid2_not_null",
                    ],
                    reverse_sql="ALTER TABLE contacts_contact DROP CONSTRAINT contacts_contact_uuid2_not_null",
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="contact",
                    constraint=models.UniqueConstraint(fields=("uuid2",), name="contacts_contact_uuid2_unique"),
                ),
                migrations.AddConstraint(
                    model_name="contact",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("uuid2__isnull", False)), name="contacts_contact_uuid2_not_null"
                    ),
                ),
            ],
        ),
    ]
