from django.db import connection, migrations
from django.db.models import Max

# Fills in uuid2 (0233) and deleted_on (0237) for existing contacts in a single pass, so each row is rewritten once.
# This has to run after every soft delete is writing deleted_on, otherwise contacts deleted in the meantime would be
# missed. It also runs before either column is indexed, so each index is built afterwards in one pass rather than
# maintained through every update.
#
# The table is walked by primary key ranges because neither column is indexed, so filtering on them alone would scan
# the whole table for every batch.

BATCH_SIZE = 10_000

SQL = """
UPDATE contacts_contact
   SET uuid2 = uuid::uuid, deleted_on = COALESCE(deleted_on, CASE WHEN NOT is_active THEN modified_on END)
 WHERE id > %(from_id)s AND id <= %(to_id)s
   AND (uuid2 IS NULL OR (NOT is_active AND deleted_on IS NULL))"""


def backfill_uuid2_and_deleted_on(apps, schema_editor, from_id: int = 0):  # pragma: no cover
    Contact = apps.get_model("contacts", "Contact")

    max_id = Contact.objects.aggregate(max_id=Max("id"))["max_id"] or 0
    num_updated = 0

    for batch_num, batch_from in enumerate(range(from_id, max_id, BATCH_SIZE), start=1):
        with connection.cursor() as cursor:
            cursor.execute(SQL, {"from_id": batch_from, "to_id": batch_from + BATCH_SIZE})
            num_updated += cursor.rowcount

        if batch_num % 100 == 0:
            print(f" > walked contacts up to id {batch_from + BATCH_SIZE} of {max_id}, updated {num_updated}")

    if num_updated:
        print(f"Backfilled uuid2 and deleted_on on {num_updated} contacts")


def apply_manual(from_id: int = 0):  # pragma: no cover
    """
    Runs the backfill outside of a deploy. A stopped run resumes from the last id its progress line printed.
    """
    from django.apps import apps

    backfill_uuid2_and_deleted_on(apps, None, from_id=from_id)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("contacts", "0237_contact_deleted_on")]

    operations = [migrations.RunPython(backfill_uuid2_and_deleted_on, migrations.RunPython.noop)]
