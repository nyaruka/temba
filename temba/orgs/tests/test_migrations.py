from datetime import timedelta

from django.utils import timezone

from temba.orgs.models import Invitation, OrgRole
from temba.tests import MigrationTest


class InvitationStatusTest(MigrationTest):
    app = "orgs"
    migrate_from = "0225_org_deletes_on"
    migrate_to = "0226_invitation_status"

    def setUpBeforeMigration(self, apps):
        OldInvitation = apps.get_model("orgs", "Invitation")
        now = timezone.now()

        def create(email, *, is_active=True, lasted_days=1):
            return OldInvitation.objects.create(
                org_id=self.org.id,
                email=email,
                secret=email,
                role_code=OrgRole.EDITOR.code,
                is_active=is_active,
                created_by_id=self.admin.id,
                created_on=now - timedelta(days=40),
                modified_by_id=self.admin.id,
                modified_on=now - timedelta(days=40 - lasted_days),
            )

        self.pending = create("pending@textit.com")
        self.accepted = create("EDITOR@textit.com", is_active=False)  # matched case-insensitively to a member
        self.expired = create("expired@textit.com", is_active=False, lasted_days=30)
        self.revoked = create("revoked@textit.com", is_active=False, lasted_days=29)

        # a member of another workspace doesn't count as having accepted this one
        self.other_member = create(self.admin2.email, is_active=False)

    def test_migration(self):
        def status(inv):
            return Invitation.objects.get(id=inv.id).status

        self.assertEqual(Invitation.STATUS_PENDING, status(self.pending))
        self.assertEqual(Invitation.STATUS_ACCEPTED, status(self.accepted))
        self.assertEqual(Invitation.STATUS_EXPIRED, status(self.expired))
        self.assertEqual(Invitation.STATUS_REVOKED, status(self.revoked))
        self.assertEqual(Invitation.STATUS_REVOKED, status(self.other_member))
