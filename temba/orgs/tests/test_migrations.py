from datetime import timedelta

from django.db import connection
from django.utils import timezone

from temba.orgs.models import Invitation, OrgRole
from temba.tests import MigrationTest


class DropInvitationIsActiveTest(MigrationTest):
    app = "orgs"
    migrate_from = "0226_invitation_status"
    migrate_to = "0227_drop_invitation_is_active"

    def setUpBeforeMigration(self, apps):
        now = timezone.now()

        def create(email, status, *, is_active=True, lasted_days=1):
            inv = Invitation.objects.create(
                org=self.org, email=email, role_code=OrgRole.EDITOR.code, created_by=self.admin, modified_by=self.admin
            )

            # is_active is no longer in the model state
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE orgs_invitation SET status = %s, is_active = %s, created_on = %s, modified_on = %s WHERE id = %s",
                    [status, is_active, now - timedelta(days=40), now - timedelta(days=40 - lasted_days), inv.id],
                )
            return inv

        self.pending = create("pending@textit.com", "P")
        self.revoked = create("revoked@textit.com", "R", is_active=True)

        # finished by the previous release while the last one was deploying
        self.missed_accepted = create("EDITOR@textit.com", "P", is_active=False)
        self.missed_expired = create("expired@textit.com", "P", is_active=False, lasted_days=30)
        self.missed_revoked = create(self.admin2.email, "P", is_active=False)  # member of another workspace only

    def test_migration(self):
        def status(inv):
            return Invitation.objects.get(id=inv.id).status

        self.assertEqual(Invitation.STATUS_PENDING, status(self.pending))
        self.assertEqual(Invitation.STATUS_REVOKED, status(self.revoked))
        self.assertEqual(Invitation.STATUS_ACCEPTED, status(self.missed_accepted))
        self.assertEqual(Invitation.STATUS_EXPIRED, status(self.missed_expired))
        self.assertEqual(Invitation.STATUS_REVOKED, status(self.missed_revoked))

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name, column_default FROM information_schema.columns "
                "WHERE table_name = 'orgs_invitation' AND column_name IN ('is_active', 'status')"
            )
            self.assertEqual([("status", None)], cursor.fetchall())
