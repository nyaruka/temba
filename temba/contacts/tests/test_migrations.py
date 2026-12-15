from django.db import connection

from temba.tests import MigrationTest


class DropContactFieldAgentAccessTest(MigrationTest):
    app = "contacts"
    migrate_from = "0253_remove_contactfield_agent_access"
    migrate_to = "0254_drop_contactfield_agent_access"

    def test_migration(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'contacts_contactfield' AND column_name = 'agent_access'"
            )
            self.assertEqual(0, cursor.fetchone()[0])
