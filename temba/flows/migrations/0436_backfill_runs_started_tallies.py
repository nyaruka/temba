from datetime import datetime, time, timedelta, timezone as tz

from django.db import connection, migrations

# Runs are archived and deleted once they've gone unmodified for the archiver's retention period, so before this many
# days ago only the runs that were modified since remain, and counting them would undercount
RUN_RETENTION_DAYS = 90

# must match mailroom's retention of runs started tallies
TALLY_RETENTION_DAYS = 400

# Counts runs on the UTC day they were created, like mailroom does. Each day's tally is only ever raised, so re-runs are
# noops, days that mailroom has been tallying are never added to, and the partial day it started on is completed. Today
# is excluded so that only increments still buffered in Valkey across midnight could be counted twice. The modified_on
# condition is implied by the created_on one but lets the scan use the runs by flow index.
BACKFILL_SQL = r"""
WITH flow AS (
    SELECT id FROM flows_flow WHERE id = %(flow_id)s AND deleted_on IS NULL FOR KEY SHARE
), started AS (
    SELECT (created_on AT TIME ZONE 'UTC')::date AS day, count(*) AS total
      FROM flows_flowrun
     WHERE flow_id = %(flow_id)s AND modified_on >= %(since)s AND created_on >= %(since)s AND created_on < %(until)s
  GROUP BY 1
)
INSERT INTO flows_flowtally AS t (flow_id, scope, count, expires_on)
     SELECT f.id, 'runs:started@' || to_char(s.day, 'YYYY-MM-DD'), s.total, s.day + %(tally_retention_days)s
       FROM started s
       JOIN flow f ON TRUE
   ORDER BY 2
ON CONFLICT (flow_id, scope) DO UPDATE SET count = excluded.count WHERE excluded.count > t.count"""


def backfill_runs_started_tallies(apps, schema_editor):  # pragma: no cover
    Flow = apps.get_model("flows", "Flow")

    with connection.cursor() as cursor:
        cursor.execute("SELECT (NOW() AT TIME ZONE 'UTC')::date")
        today = cursor.fetchone()[0]

    params = {
        "since": datetime.combine(today - timedelta(days=RUN_RETENTION_DAYS), time(0), tzinfo=tz.utc),
        "until": datetime.combine(today, time(0), tzinfo=tz.utc),
        "tally_retention_days": TALLY_RETENTION_DAYS,
    }

    flow_ids = list(Flow.objects.filter(deleted_on=None).order_by("id").values_list("id", flat=True))
    num_written = 0

    for i, flow_id in enumerate(flow_ids):
        with connection.cursor() as cursor:
            cursor.execute(BACKFILL_SQL, {**params, "flow_id": flow_id})
            num_written += cursor.rowcount

        if (i + 1) % 10000 == 0:
            print(f" > backfilled runs started tallies for {i + 1}/{len(flow_ids)} flows")

    if num_written:
        print(f"Wrote {num_written} runs started tallies")


def apply_manual():  # pragma: no cover
    from django.apps import apps

    backfill_runs_started_tallies(apps, None)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("flows", "0435_merge_msgsin_date_tallies")]

    operations = [migrations.RunPython(backfill_runs_started_tallies, migrations.RunPython.noop)]
