from datetime import timedelta

from django.core import mail
from django.utils import timezone

from temba.orgs.models import Invitation, OrgRole
from temba.orgs.tasks import expire_invitations
from temba.tests import TembaTest
from temba.tickets.models import Team
from temba.users.models import User


class InvitationTest(TembaTest):
    def test_model(self):
        invitation = Invitation.create(self.org, self.admin, "InvitedEditor@TextIt.com", OrgRole.EDITOR)
        self.assertEqual("invitededitor@textit.com", invitation.email)

        self.assertEqual(OrgRole.EDITOR, invitation.role)

        invitation.send()

        self.assertEqual(1, len(mail.outbox))
        self.assertEqual(["invitededitor@textit.com"], mail.outbox[0].recipients())
        self.assertEqual("[Nyaruka] Invitation to join workspace", mail.outbox[0].subject)
        self.assertIn(f"https://app.rapidpro.io/org/join/{invitation.secret}/", mail.outbox[0].body)

        new_editor = User.create("invitededitor@textit.com", "Bob", "", "Qwerty123", "en-US")
        invitation.accept(new_editor)

        self.assertEqual(1, self.admin.notifications.count())
        self.assertEqual(Invitation.STATUS_ACCEPTED, invitation.status)
        self.assertEqual({self.editor, new_editor}, set(self.org.get_users(roles=[OrgRole.EDITOR])))

        # invite an agent user to a specific team
        sales = Team.create(self.org, self.admin, "Sales", topics=[])
        invitation = Invitation.create(self.org, self.admin, "invitedoperator@textit.com", OrgRole.OPERATOR, team=sales)

        self.assertEqual(OrgRole.OPERATOR, invitation.role)
        self.assertEqual(sales, invitation.team)

        invitation.send()
        new_agent = User.create("invitedoperator@textit.com", "Bob", "", "Qwerty123", "en-US")
        invitation.accept(new_agent)

        self.assertEqual({self.operator, new_agent}, set(self.org.get_users(roles=[OrgRole.OPERATOR])))
        self.assertEqual({new_agent}, set(sales.get_users()))

    def test_expire_task(self):
        def create(email, status, created_days_ago, modified_days_ago):
            invitation = Invitation.objects.create(
                org=self.org,
                role_code="E",
                email=email,
                status=status,
                created_by=self.admin,
                created_on=timezone.now() - timedelta(days=created_days_ago),
                modified_by=self.admin,
            )
            Invitation.objects.filter(id=invitation.id).update(
                modified_on=timezone.now() - timedelta(days=modified_days_ago)
            )
            return invitation

        old_pending = create("a@textit.com", Invitation.STATUS_PENDING, 31, 31)
        new_pending = create("b@textit.com", Invitation.STATUS_PENDING, 29, 29)
        old_accepted = create("c@textit.com", Invitation.STATUS_ACCEPTED, 40, 31)
        new_accepted = create("d@textit.com", Invitation.STATUS_ACCEPTED, 40, 29)
        old_revoked = create("e@textit.com", Invitation.STATUS_REVOKED, 40, 31)
        old_expired = create("f@textit.com", Invitation.STATUS_EXPIRED, 70, 31)

        self.assertEqual({"expired": 1, "deleted": 3}, expire_invitations())

        old_pending.refresh_from_db()
        new_pending.refresh_from_db()
        new_accepted.refresh_from_db()

        self.assertEqual(Invitation.STATUS_EXPIRED, old_pending.status)
        self.assertEqual(Invitation.STATUS_PENDING, new_pending.status)
        self.assertEqual(Invitation.STATUS_ACCEPTED, new_accepted.status)
        self.assertFalse(Invitation.objects.filter(id__in=[old_accepted.id, old_revoked.id, old_expired.id]).exists())

        # newly expired invitation is kept for now
        self.assertEqual({"expired": 0, "deleted": 0}, expire_invitations())
