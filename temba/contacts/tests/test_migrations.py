import importlib
from datetime import datetime, timezone as tzone
from unittest.mock import patch

from django.db import connection

from temba.tests import MigrationTest


def get_uuid2(contact) -> str | None:
    # uuid2 is no longer in the model state
    with connection.cursor() as cursor:
        cursor.execute("SELECT uuid2::text FROM contacts_contact WHERE id = %s", [contact.id])
        return cursor.fetchone()[0]


class BackfillUUID2AndDeletedOnTest(MigrationTest):
    app = "contacts"
    migrate_from = "0237_contact_deleted_on"
    migrate_to = "0238_backfill_contact_uuid2_and_deleted_on"

    def setUpBeforeMigration(self, apps):
        self.active = self.create_contact("Ann", phone="+250788000001")
        self.deleted = self.create_contact("Bob", phone="+250788000002")
        self.already_deleted = self.create_contact("Cat", phone="+250788000003")

        self.modified_on = datetime(2026, 1, 2, 3, 4, 5, tzinfo=tzone.utc)
        self.deleted_on = datetime(2026, 2, 3, 4, 5, 6, tzinfo=tzone.utc)

        # is_active only exists in the historical model
        OldContact = apps.get_model("contacts", "Contact")
        OldContact.objects.filter(id=self.deleted.id).update(is_active=False, modified_on=self.modified_on)
        OldContact.objects.filter(id=self.already_deleted.id).update(
            is_active=False, modified_on=self.modified_on, deleted_on=self.deleted_on
        )

        # the trigger fills uuid2 on insert, so clear it to look like a contact created before the trigger existed
        with connection.cursor() as cursor:
            cursor.execute("UPDATE contacts_contact SET uuid2 = NULL")

    def test_migration(self):
        for contact in (self.active, self.deleted, self.already_deleted):
            contact.refresh_from_db()
            self.assertEqual(contact.uuid, get_uuid2(contact))

        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.modified_on, self.deleted.deleted_on)
        self.assertEqual(self.deleted_on, self.already_deleted.deleted_on)

        # rerun in small batches over an active contact missing uuid2 and a deleted one only missing deleted_on
        migration = importlib.import_module("temba.contacts.migrations.0238_backfill_contact_uuid2_and_deleted_on")

        with connection.cursor() as cursor:
            cursor.execute("UPDATE contacts_contact SET uuid2 = NULL WHERE id = %s", [self.active.id])
            cursor.execute("UPDATE contacts_contact SET deleted_on = NULL WHERE id = %s", [self.deleted.id])

        with patch.object(migration, "BATCH_SIZE", 100):
            migration.backfill_uuid2_and_deleted_on(self.apps, None)

        self.active.refresh_from_db()
        self.deleted.refresh_from_db()
        self.assertEqual(self.active.uuid, get_uuid2(self.active))
        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.modified_on, self.deleted.deleted_on)

        # a run resumed past a contact's id leaves it alone
        with connection.cursor() as cursor:
            cursor.execute("UPDATE contacts_contact SET uuid2 = NULL WHERE id = %s", [self.active.id])

        migration.backfill_uuid2_and_deleted_on(self.apps, None, from_id=self.active.id)

        self.active.refresh_from_db()
        self.assertIsNone(get_uuid2(self.active))


class DropContactIsActiveTest(MigrationTest):
    app = "contacts"
    migrate_from = "0240_remove_contact_is_active"
    migrate_to = "0241_drop_contact_is_active"

    def setUpBeforeMigration(self, apps):
        self.active = self.create_contact("Ann", phone="+250788000001")
        self.deleted = self.create_contact("Bob", phone="+250788000002")
        self.missed = self.create_contact("Cat", phone="+250788000003")

        self.modified_on = datetime(2026, 1, 2, 3, 4, 5, tzinfo=tzone.utc)
        self.deleted_on = datetime(2026, 2, 3, 4, 5, 6, tzinfo=tzone.utc)

        # is_active is no longer in the model state
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE contacts_contact SET is_active = FALSE, deleted_on = %s WHERE id = %s",
                [self.deleted_on, self.deleted.id],
            )
            cursor.execute(
                "UPDATE contacts_contact SET is_active = FALSE, modified_on = %s WHERE id = %s",
                [self.modified_on, self.missed.id],
            )

    def test_migration(self):
        for contact in (self.active, self.deleted, self.missed):
            contact.refresh_from_db()

        self.assertIsNone(self.active.deleted_on)
        self.assertEqual(self.deleted_on, self.deleted.deleted_on)
        self.assertEqual(self.modified_on, self.missed.deleted_on)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'contacts_contact' AND column_name = 'is_active'"
            )
            self.assertEqual(0, cursor.fetchone()[0])
