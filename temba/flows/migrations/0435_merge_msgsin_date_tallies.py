from django.db import connection, migrations
from django.db.models import Max

FLOW_BATCH_SIZE = 100

# Moves daily incoming counts from msgsin:date:<day> to the msgsin:date@<day> form of other daily tallies. As one
# statement that adds exactly the deleted amounts, a mailroom flush into either form mid-migration is never lost.
MERGE_SQL = """
WITH old AS (
    DELETE FROM flows_flowtally
     WHERE flow_id > %(from_id)s AND flow_id <= %(to_id)s AND scope LIKE 'msgsin:date:%%'
 RETURNING flow_id, 'msgsin:date@' || substr(scope, length('msgsin:date:') + 1) AS scope, count, expires_on
)
INSERT INTO flows_flowtally AS t (flow_id, scope, count, expires_on)
     SELECT flow_id, scope, count, expires_on FROM old
   ORDER BY 1, 2
ON CONFLICT (flow_id, scope) DO UPDATE SET count = t.count + excluded.count"""


def merge_msgsin_date_tallies(apps, schema_editor):  # pragma: no cover
    Flow = apps.get_model("flows", "Flow")

    max_id = Flow.objects.aggregate(max_id=Max("id"))["max_id"] or 0
    num_merged = 0

    for from_id in range(0, max_id, FLOW_BATCH_SIZE):
        with connection.cursor() as cursor:
            cursor.execute(MERGE_SQL, {"from_id": from_id, "to_id": from_id + FLOW_BATCH_SIZE})
            num_merged += cursor.rowcount

    if num_merged:
        print(f"Merged {num_merged} daily incoming message flow tallies")


def apply_manual():  # pragma: no cover
    from django.apps import apps

    merge_msgsin_date_tallies(apps, None)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("flows", "0434_drop_flow_is_active")]

    operations = [migrations.RunPython(merge_msgsin_date_tallies, migrations.RunPython.noop)]
