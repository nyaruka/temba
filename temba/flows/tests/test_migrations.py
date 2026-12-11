import importlib
from datetime import date, datetime, time, timedelta, timezone as tzone
from uuid import uuid4

from django.apps import apps as django_apps
from django.db import connection
from django.utils import timezone

from temba.flows.models import FlowRun
from temba.tests import MigrationTest


class DropFlowIsActiveTest(MigrationTest):
    app = "flows"
    migrate_from = "0433_remove_flow_is_active"
    migrate_to = "0434_drop_flow_is_active"

    def setUpBeforeMigration(self, apps):
        self.active = self.create_flow("Ann")
        self.deleted = self.create_flow("Bob")
        self.missed = self.create_flow("Cat")

        self.modified_on = datetime(2026, 1, 2, 3, 4, 5, tzinfo=tzone.utc)
        self.deleted_on = datetime(2026, 2, 3, 4, 5, 6, tzinfo=tzone.utc)

        # is_active is no longer in the model state
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE flows_flow SET is_active = FALSE, deleted_on = %s WHERE id = %s",
                [self.deleted_on, self.deleted.id],
            )
            cursor.execute(
                "UPDATE flows_flow SET is_active = FALSE, modified_on = %s WHERE id = %s",
                [self.modified_on, self.missed.id],
            )

    def test_migration(self):
        for flow in (self.active, self.deleted, self.missed):
            flow.refresh_from_db()

        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.deleted_on, self.deleted.deleted_on)
        self.assertEqual(self.modified_on, self.missed.deleted_on)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'flows_flow' AND column_name = 'is_active'"
            )
            self.assertEqual(0, cursor.fetchone()[0])


class MergeMsgsInDateTalliesTest(MigrationTest):
    app = "flows"
    migrate_from = "0434_drop_flow_is_active"
    migrate_to = "0435_merge_msgsin_date_tallies"

    def setUpBeforeMigration(self, apps):
        self.flow1 = self.create_flow("Flow 1")
        self.flow2 = self.create_flow("Flow 2")

        self.flow1.tallies.create(scope="msgsin:date:2026-12-01", count=3, expires_on=date(2028, 1, 5))  # only old
        self.flow1.tallies.create(scope="msgsin:date:2026-12-02", count=4, expires_on=date(2028, 1, 6))  # both
        self.flow1.tallies.create(scope="msgsin:date@2026-12-02", count=5, expires_on=date(2028, 1, 6))
        self.flow1.tallies.create(scope="msgsin:date@2026-12-03", count=6, expires_on=date(2028, 1, 7))  # only new
        self.flow1.tallies.create(scope="msgsin:hour:13", count=7)
        self.flow1.tallies.create(scope="segment:abc", count=8)
        self.flow2.tallies.create(scope="msgsin:date:2026-12-02", count=9, expires_on=date(2028, 1, 6))

    def test_migration(self):
        def tallies(flow):
            return {t.scope: (t.count, t.expires_on) for t in flow.tallies.all()}

        self.assertEqual(
            {
                "msgsin:date@2026-12-01": (3, date(2028, 1, 5)),
                "msgsin:date@2026-12-02": (9, date(2028, 1, 6)),
                "msgsin:date@2026-12-03": (6, date(2028, 1, 7)),
                "msgsin:hour:13": (7, None),
                "segment:abc": (8, None),
            },
            tallies(self.flow1),
        )
        self.assertEqual({"msgsin:date@2026-12-02": (9, date(2028, 1, 6))}, tallies(self.flow2))


class BackfillRunsStartedTalliesTest(MigrationTest):
    app = "flows"
    migrate_from = "0435_merge_msgsin_date_tallies"
    migrate_to = "0436_backfill_runs_started_tallies"

    def setUpBeforeMigration(self, apps):
        contact = self.create_contact("Ann", phone="+250788000001")
        today = timezone.now().astimezone(tzone.utc).date()

        def day(days_ago: int):
            return today - timedelta(days=days_ago)

        def at_noon(days_ago: int):
            return datetime.combine(day(days_ago), time(12), tzinfo=tzone.utc)

        def create_runs(flow, num: int, created_on, modified_on=None):
            for _ in range(num):
                FlowRun.objects.create(
                    org=self.org,
                    flow=flow,
                    contact=contact,
                    status=FlowRun.STATUS_COMPLETED,
                    session_uuid=uuid4(),
                    created_on=created_on,
                    modified_on=modified_on or created_on,
                    exited_on=modified_on or created_on,
                )

        self.flow1 = self.create_flow("Flow 1")
        self.flow2 = self.create_flow("Flow 2")
        self.deleted = self.create_flow("Deleted")
        self.deleted.deleted_on = timezone.now()
        self.deleted.save(update_fields=("deleted_on",))

        create_runs(self.flow1, 2, at_noon(89))
        create_runs(self.flow1, 1, at_noon(5))
        create_runs(self.flow1, 3, at_noon(2))  # partially tallied by mailroom
        create_runs(self.flow1, 1, at_noon(1))  # more tallied by mailroom than remain
        create_runs(self.flow1, 1, at_noon(0))  # today is left to mailroom
        create_runs(self.flow1, 1, at_noon(91), modified_on=at_noon(3))  # before the runs retention period
        create_runs(self.flow2, 4, at_noon(30))
        create_runs(self.deleted, 1, at_noon(5))

        self.flow1.tallies.create(scope=f"runs:started@{day(2)}", count=1, expires_on=date(2028, 1, 5))
        self.flow1.tallies.create(scope=f"runs:started@{day(1)}", count=5, expires_on=date(2028, 1, 6))
        self.flow1.tallies.create(scope=f"runs:started@{day(0)}", count=1, expires_on=date(2028, 1, 7))
        self.flow1.tallies.create(scope="runs:completed", count=9)

        self.day, self.today = day, today

    def test_migration(self):
        day, retention = self.day, timedelta(days=400)

        def tallies(flow):
            return {t.scope: (t.count, t.expires_on) for t in flow.tallies.all()}

        expected = {
            f"runs:started@{day(89)}": (2, day(89) + retention),
            f"runs:started@{day(5)}": (1, day(5) + retention),
            f"runs:started@{day(2)}": (3, date(2028, 1, 5)),
            f"runs:started@{day(1)}": (5, date(2028, 1, 6)),
            f"runs:started@{day(0)}": (1, date(2028, 1, 7)),
            "runs:completed": (9, None),
        }
        self.assertEqual(expected, tallies(self.flow1))
        self.assertEqual({f"runs:started@{day(30)}": (4, day(30) + retention)}, tallies(self.flow2))
        self.assertEqual({}, tallies(self.deleted))

        # running again changes nothing
        migration = importlib.import_module("temba.flows.migrations.0436_backfill_runs_started_tallies")
        migration.backfill_runs_started_tallies(django_apps, None)

        self.assertEqual(expected, tallies(self.flow1))
