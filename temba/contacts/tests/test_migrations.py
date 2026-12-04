from datetime import datetime, timezone as tzone

from django.db import connection

from temba.tests import MigrationTest


class DropContactGroupIsActiveTest(MigrationTest):
    app = "contacts"
    migrate_from = "0248_remove_contactgroup_is_active"
    migrate_to = "0249_drop_contactgroup_is_active"

    def setUpBeforeMigration(self, apps):
        self.active = self.create_group("Ann", contacts=[])
        self.deleted = self.create_group("Bob", contacts=[])
        self.missed = self.create_group("Cat", contacts=[])

        self.modified_on = datetime(2026, 1, 2, 3, 4, 5, tzinfo=tzone.utc)
        self.deleted_on = datetime(2026, 2, 3, 4, 5, 6, tzinfo=tzone.utc)

        # is_active is no longer in the model state
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE contacts_contactgroup SET is_active = FALSE, deleted_on = %s WHERE id = %s",
                [self.deleted_on, self.deleted.id],
            )
            cursor.execute(
                "UPDATE contacts_contactgroup SET is_active = FALSE, modified_on = %s WHERE id = %s",
                [self.modified_on, self.missed.id],
            )

    def test_migration(self):
        for group in (self.active, self.deleted, self.missed):
            group.refresh_from_db()

        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.deleted_on, self.deleted.deleted_on)
        self.assertEqual(self.modified_on, self.missed.deleted_on)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'contacts_contactgroup' AND column_name = 'is_active'"
            )
            self.assertEqual(0, cursor.fetchone()[0])
