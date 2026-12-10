from django.db import connection

from temba.contacts.models import ContactField
from temba.tests import MigrationTest


class CatchUpContactFieldOperatorAccessTest(MigrationTest):
    app = "contacts"
    migrate_from = "0251_backfill_contactfield_operator_access"
    migrate_to = "0252_catch_up_contactfield_operator_access"

    def setUpBeforeMigration(self, apps):
        self.hidden = self.create_field("hidden", "Hidden")
        self.view = self.create_field("view", "View")
        self.edit = self.create_field("edit", "Edit")

        # as the previous release would have left them after changing only agent_access
        with connection.cursor() as cursor:
            for field, access in ((self.hidden, "N"), (self.view, "V"), (self.edit, "E")):
                cursor.execute(
                    "UPDATE contacts_contactfield SET agent_access = %s, operator_access = 'V' WHERE id = %s",
                    [access, field.id],
                )

    def test_migration(self):
        for field in (self.hidden, self.view, self.edit):
            field.refresh_from_db()

        self.assertEqual(ContactField.ACCESS_NONE, self.hidden.operator_access)
        self.assertEqual(ContactField.ACCESS_VIEW, self.view.operator_access)
        self.assertEqual(ContactField.ACCESS_EDIT, self.edit.operator_access)


class RemoveContactFieldAgentAccessTest(MigrationTest):
    app = "contacts"
    migrate_from = "0252_catch_up_contactfield_operator_access"
    migrate_to = "0253_remove_contactfield_agent_access"

    def setUpBeforeMigration(self, apps):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE contacts_contactfield ALTER COLUMN agent_access DROP DEFAULT")

    def test_migration(self):
        # fields can be created without setting agent_access, which takes its database default
        field = self.create_field("secret", "Secret", operator_access=ContactField.ACCESS_NONE)

        with connection.cursor() as cursor:
            cursor.execute("SELECT agent_access FROM contacts_contactfield WHERE id = %s", [field.id])
            self.assertEqual("V", cursor.fetchone()[0])
