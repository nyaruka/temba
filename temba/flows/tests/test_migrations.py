from datetime import date, datetime, timezone as tzone

from django.db import connection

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
