from datetime import datetime, timezone as tzone

from django.db import connection

from temba.tests import MigrationTest


class DropChannelIsActiveTest(MigrationTest):
    app = "channels"
    migrate_from = "0237_remove_channel_is_active"
    migrate_to = "0238_drop_channel_is_active"

    def setUpBeforeMigration(self, apps):
        self.active = self.create_channel("A", "Ann", "+250788000001")
        self.deleted = self.create_channel("A", "Bob", "+250788000002")
        self.missed = self.create_channel("A", "Cat", "+250788000003")

        self.modified_on = datetime(2026, 1, 2, 3, 4, 5, tzinfo=tzone.utc)
        self.deleted_on = datetime(2026, 2, 3, 4, 5, 6, tzinfo=tzone.utc)

        # is_active is no longer in the model state
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE channels_channel SET is_active = FALSE, deleted_on = %s WHERE id = %s",
                [self.deleted_on, self.deleted.id],
            )
            cursor.execute(
                "UPDATE channels_channel SET is_active = FALSE, modified_on = %s WHERE id = %s",
                [self.modified_on, self.missed.id],
            )

    def test_migration(self):
        for channel in (self.active, self.deleted, self.missed):
            channel.refresh_from_db()

        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.deleted_on, self.deleted.deleted_on)
        self.assertEqual(self.modified_on, self.missed.deleted_on)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'channels_channel' AND column_name = 'is_active'"
            )
            self.assertEqual(0, cursor.fetchone()[0])

            cursor.execute("SELECT count(*) FROM pg_indexes WHERE indexname = 'channels_android_last_seen'")
            self.assertEqual(0, cursor.fetchone()[0])
