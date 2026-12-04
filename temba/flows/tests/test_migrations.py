from datetime import datetime, timezone as tzone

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
