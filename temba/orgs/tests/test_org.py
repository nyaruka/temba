import io
import tempfile
from datetime import date, datetime, timedelta, timezone as tzone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, connection
from django.db.models import F, Model
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone

from temba.ai.models import LLM
from temba.ai.types.openai.type import OpenAIType
from temba.api.models import Resthook, WebHookEvent
from temba.archives.models import Archive
from temba.campaigns.models import Campaign, CampaignEvent
from temba.contacts.models import ContactExport, ContactField, ContactFire, ContactImport, ContactImportBatch
from temba.flows.models import FlowLabel, FlowRun, FlowSession, FlowStart, FlowStartCount, ResultsExport
from temba.globals.models import Global
from temba.knowledge.models import Article, ArticleImage, KnowledgeChunk, KnowledgeItem, KnowledgeSource
from temba.locations.models import AdminBoundary
from temba.msgs.models import MessageExport, Msg
from temba.notifications.incidents.builtin import ChannelDisconnectedIncidentType
from temba.notifications.types.builtin import ExportFinishedNotificationType
from temba.orgs.models import Export, Invitation, Org, OrgMembership, OrgRole
from temba.orgs.signals import org_status_changed
from temba.orgs.tasks import (
    delete_suspended_orgs,
    purge_deleted_orgs,
    restart_stalled_exports,
    suspend_restricted_orgs,
)
from temba.request_logs.models import HTTPLog
from temba.schedules.models import Schedule
from temba.templates.models import TemplateTranslation
from temba.tests import TembaTest, mock_mailroom
from temba.tests.base import get_contact_search
from temba.tickets.models import Shortcut, Team, TicketExport, Topic
from temba.triggers.models import Trigger
from temba.utils import json
from temba.utils.uuid import uuid4


class OrgTest(TembaTest):
    def test_create(self):
        new_org = Org.create(self.admin, "Cool Stuff", ZoneInfo("Africa/Kigali"))
        self.assertEqual("Cool Stuff", new_org.name)
        self.assertEqual(self.admin, new_org.created_by)
        self.assertEqual("en-us", new_org.language)
        self.assertEqual(["eng"], new_org.flow_languages)
        self.assertEqual("D", new_org.date_format)
        self.assertEqual(str(new_org.timezone), "Africa/Kigali")
        self.assertIn(self.admin, self.org.get_admins())
        self.assertEqual(f'<Org: id={new_org.id} name="Cool Stuff">', repr(new_org))

        # initialize gave it both system knowledge sources
        self.assertEqual(
            {("Shortcuts", "shortcuts"), ("Helpdesk", "helpdesk")},
            set(new_org.sources.filter(is_system=True).values_list("name", "source_type")),
        )

        # as well as system fields, system groups and the sample flows
        self.assertEqual(
            {"created_on", "last_seen_on"},
            set(new_org.fields.filter(is_system=True).values_list("key", flat=True)),
        )
        self.assertEqual(
            {"\\Active", "\\Archived", "\\Blocked", "\\Stopped", "Open Tickets"},
            set(new_org.groups.filter(is_system=True).values_list("name", flat=True)),
        )
        self.assertEqual(
            {"Sample Flow - Order Status Checker", "Sample Flow - Satisfaction Survey", "Sample Flow - Simple Poll"},
            set(new_org.flows.values_list("name", flat=True)),
        )

        # if timezone is US, should get MMDDYYYY dates
        new_org = Org.create(self.admin, "Cool Stuff", ZoneInfo("America/Los_Angeles"))
        self.assertEqual("M", new_org.date_format)
        self.assertEqual(str(new_org.timezone), "America/Los_Angeles")

    def test_get_users(self):
        admin3 = self.create_user("bob@textit.com")

        self.org.add_user(admin3, OrgRole.ADMINISTRATOR)
        self.org2.add_user(self.admin, OrgRole.ADMINISTRATOR)

        self.assertEqual(
            [self.admin, self.editor, admin3],
            list(self.org.get_users(roles=[OrgRole.ADMINISTRATOR, OrgRole.EDITOR]).order_by("id")),
        )
        self.assertEqual(
            [self.admin, self.admin2],
            list(self.org2.get_users(roles=[OrgRole.ADMINISTRATOR, OrgRole.EDITOR]).order_by("id")),
        )

        self.assertEqual([self.admin, admin3], list(self.org.get_admins().order_by("id")))
        self.assertEqual([self.admin, self.admin2], list(self.org2.get_admins().order_by("id")))

        self.assertTrue(self.org.has_user(admin3))
        self.assertFalse(self.org.has_user(self.admin2))

    def test_get_membership(self):
        group_admin = self.create_user("gad@textit.com")
        self.create_admin_group("Global Admins", orgs=[self.org], users=[group_admin, self.agent])

        org = Org.objects.get(id=self.org.id)

        # a regular member's membership is the same either way, fetched along with the admin group check
        with self.assertNumQueries(1):
            membership = org.get_membership(self.editor, explicit_only=True)
            self.assertEqual(OrgRole.EDITOR, membership.role)
            self.assertEqual(membership, org.get_membership(self.editor))
            self.assertEqual(OrgRole.EDITOR, org.get_user_role(self.editor))

        # admin group members are administrators, even if they have an explicit membership
        with self.assertNumQueries(1):
            self.assertEqual(OrgRole.AGENT, org.get_membership(self.agent, explicit_only=True).role)
            membership = org.get_membership(self.agent)
            self.assertIsNone(membership.id)
            self.assertEqual(OrgRole.ADMINISTRATOR, membership.role)
            self.assertIsNone(membership.team)
            self.assertTrue(membership.can_assign)
            self.assertTrue(membership.can_reply_non_own)
            self.assertEqual(OrgRole.ADMINISTRATOR, org.get_user_role(self.agent))

        self.assertIsNone(org.get_membership(group_admin, explicit_only=True))
        self.assertEqual(OrgRole.ADMINISTRATOR, org.get_membership(group_admin).role)
        self.assertEqual(OrgRole.ADMINISTRATOR, org.get_user_role(group_admin))

        # users with no access to the org have no membership either way
        self.assertIsNone(org.get_membership(self.admin2, explicit_only=True))
        self.assertIsNone(org.get_membership(self.admin2))
        self.assertIsNone(org.get_user_role(self.admin2))

    def test_get_owner(self):
        self.org.created_by = self.agent
        self.org.save(update_fields=("created_by",))

        # admins take priority
        self.assertEqual(self.admin, self.org.get_owner())

        OrgMembership.objects.filter(org=self.org, role_code="A").delete()

        # then editors etc
        self.assertEqual(self.editor, self.org.get_owner())

        OrgMembership.objects.filter(org=self.org, role_code=OrgRole.EDITOR.code).delete()
        OrgMembership.objects.filter(org=self.org, role_code=OrgRole.AGENT.code).delete()

        # finally defaulting to org creator
        self.assertEqual(self.agent, self.org.get_owner())

    def test_format_datetime(self):
        self.org.timezone = ZoneInfo("America/Mexico_City")
        self.org.save(update_fields=("timezone",))

        date1 = datetime(2000, 1, 1, tzinfo=tzone.utc)

        self.assertEqual(self.org.format_datetime(date1), "31-12-1999 18:00")

        invalid_date = datetime(1, 1, 1, 0, 0, tzinfo=tzone(timedelta(days=-1, seconds=62640), "-06:36"))

        self.assertEqual(self.org.format_datetime(invalid_date), "")

    def test_get_estimated_send_time(self):
        channel2 = self.create_channel("TG", "Telegram", "1234")
        channel2.tps = 100
        channel2.save(update_fields=("tps",))

        # with no recent counts, messages are balanced equally across channels
        self.assertEqual(timedelta(seconds=50), self.org.get_estimated_send_time(1000))

        today = timezone.now().date()
        self.create_channel_tally(self.channel, "text:out", today - timedelta(days=1), 90)
        self.create_channel_tally(channel2, "text:in", today, 10)
        self.create_channel_tally(channel2, "text:out", today - timedelta(days=31), 1000)  # too old
        self.create_channel_tally(channel2, "voice:out", today, 1000)  # not text

        # otherwise by their share of recent messages, so 900 messages at 10/s is the longest
        self.assertEqual(timedelta(seconds=90), self.org.get_estimated_send_time(1000))

    def test_get_unique_slug(self):
        self.org.slug = "allo"
        self.org.save(update_fields=("slug",))

        self.assertEqual(Org.get_unique_slug("foo"), "foo")
        self.assertEqual(Org.get_unique_slug("Which part?"), "which-part")
        self.assertEqual(Org.get_unique_slug("Allo"), "allo-2")

    def test_status(self):
        suspends_on = datetime(2026, 12, 1, 12, 0, 0, tzinfo=tzone.utc)

        def assert_org(org, status, reason=None, suspends_on=None, *, changed=True):
            org.refresh_from_db()
            self.assertEqual(status, org.status)
            self.assertEqual(reason, org.status_reason)
            self.assertEqual(changed, org.status_changed_on is not None)
            self.assertEqual(suspends_on, org.suspends_on)

        signalled = []

        def on_status_changed(sender, org, status, **kwargs):
            signalled.append((org, status))

        def assert_signalled(*expected):
            self.assertEqual(list(expected), signalled)
            signalled.clear()

        org_status_changed.connect(on_status_changed)
        self.addCleanup(org_status_changed.disconnect, on_status_changed)

        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))
        org1_child1 = self.org.create_new(self.admin, "Child 1", tzone.utc, as_child=True)
        org1_child2 = self.org.create_new(self.admin, "Child 2", tzone.utc, as_child=True)

        self.assertIsNone(self.org.send_blocker)

        # the parent reason is only given to children by their parent
        with self.assertRaises(AssertionError):
            org1_child1.restrict(Org.RESTRICTED_PARENT)

        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=suspends_on)

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_BILLING, suspends_on)
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)
        assert_org(org1_child2, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)
        assert_org(self.org2, Org.STATUS_ACTIVE, changed=False)
        assert_signalled(
            (self.org, Org.STATUS_RESTRICTED),
            (org1_child1, Org.STATUS_RESTRICTED),
            (org1_child2, Org.STATUS_RESTRICTED),
        )
        self.assertEqual(Org.BLOCKER_RESTRICTED, self.org.send_blocker)

        # restricted workspaces can't create children
        with self.assertRaises(AssertionError):
            self.org.create_new(self.admin, "Child 3", tzone.utc, as_child=True)

        self.org.restrict(Org.RESTRICTED_STAFF)  # noop as already restricted

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_BILLING, suspends_on)
        assert_signalled()

        # suspending keeps the reason for the restriction
        self.org.suspend()

        assert_org(self.org, Org.STATUS_SUSPENDED, Org.RESTRICTED_BILLING)
        assert_org(org1_child1, Org.STATUS_SUSPENDED, Org.RESTRICTED_PARENT)
        assert_org(org1_child2, Org.STATUS_SUSPENDED, Org.RESTRICTED_PARENT)
        assert_org(self.org2, Org.STATUS_ACTIVE, changed=False)
        assert_signalled(
            (self.org, Org.STATUS_SUSPENDED),
            (org1_child1, Org.STATUS_SUSPENDED),
            (org1_child2, Org.STATUS_SUSPENDED),
        )
        self.assertEqual(Org.BLOCKER_SUSPENDED, self.org.send_blocker)

        self.org.suspend()  # noop
        self.org.restrict(Org.RESTRICTED_STAFF)  # noop as suspension is stronger

        assert_org(self.org, Org.STATUS_SUSPENDED, Org.RESTRICTED_BILLING)
        assert_signalled()

        self.org.reactivate()

        assert_org(self.org, Org.STATUS_ACTIVE)
        assert_org(org1_child1, Org.STATUS_ACTIVE)
        assert_org(self.org2, Org.STATUS_ACTIVE, changed=False)
        assert_signalled(
            (self.org, Org.STATUS_ACTIVE),
            (org1_child1, Org.STATUS_ACTIVE),
            (org1_child2, Org.STATUS_ACTIVE),
        )
        self.assertIsNone(self.org.send_blocker)

        self.org.reactivate()  # noop
        assert_signalled()

        # without a time to be suspended, a restriction lasts until it's lifted
        self.org.restrict(Org.RESTRICTED_STAFF)
        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_STAFF)

        self.org.reactivate()

        assert_org(self.org, Org.STATUS_ACTIVE)
        assert_signalled((self.org, Org.STATUS_RESTRICTED), (self.org, Org.STATUS_ACTIVE))

        # flagging a child only restricts that child
        org1_child1.flag()

        assert_org(self.org, Org.STATUS_ACTIVE)
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_org(org1_child2, Org.STATUS_ACTIVE)
        assert_signalled((org1_child1, Org.STATUS_RESTRICTED))
        self.assertTrue(org1_child1.is_flagged)
        self.assertEqual(Org.BLOCKER_FLAGGED, org1_child1.send_blocker)
        self.assertIsNone(org1_child1.write_blocker)
        self.assertEqual(Org.BLOCKER_FLAGGED, org1_child1.import_blocker)

        # as does flagging a parent
        self.org.flag()

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_org(org1_child2, Org.STATUS_ACTIVE)
        assert_signalled((self.org, Org.STATUS_RESTRICTED))

        self.org.flag()  # noop as already flagged
        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=suspends_on)  # noop as billing doesn't replace a flag

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_signalled()

        # unflagging the parent leaves its flagged child alone
        self.org.unflag()

        assert_org(self.org, Org.STATUS_ACTIVE)
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_signalled((self.org, Org.STATUS_ACTIVE))

        self.org.unflag()  # noop as not flagged
        assert_signalled()

        # a billing restriction of the parent doesn't replace the flag of a child
        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=suspends_on)

        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_org(org1_child2, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)
        assert_signalled(
            (self.org, Org.STATUS_RESTRICTED),
            (org1_child2, Org.STATUS_RESTRICTED),
        )

        # and when the flag is lifted, the child goes back to sharing its parent's restriction
        org1_child1.unflag()
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)
        assert_signalled((org1_child1, Org.STATUS_RESTRICTED))

        # flagging replaces a billing or limits restriction, but children keep it until their parent is active again
        self.org.flag()

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)
        assert_org(org1_child2, Org.STATUS_RESTRICTED, Org.RESTRICTED_PARENT, suspends_on)

        assert_signalled((self.org, Org.STATUS_RESTRICTED))

        self.org.unflag()
        assert_org(org1_child1, Org.STATUS_ACTIVE)
        assert_org(org1_child2, Org.STATUS_ACTIVE)
        assert_signalled(
            (self.org, Org.STATUS_ACTIVE),
            (org1_child1, Org.STATUS_ACTIVE),
            (org1_child2, Org.STATUS_ACTIVE),
        )

        self.org.restrict(Org.RESTRICTED_LIMITS, suspends_on=suspends_on)
        org1_child1.flag()  # replaces the limits restriction it shared with its parent
        assert_org(org1_child1, Org.STATUS_RESTRICTED, Org.RESTRICTED_FLAGGED)
        self.org.reactivate()
        org1_child1.unflag()
        assert_org(org1_child1, Org.STATUS_ACTIVE)

        # but not a staff restriction
        self.org.restrict(Org.RESTRICTED_STAFF)
        self.org.flag()

        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_STAFF)
        self.org.unflag()  # noop as not flagged
        assert_org(self.org, Org.STATUS_RESTRICTED, Org.RESTRICTED_STAFF)
        self.org.reactivate()

        # staff restrictions and suspensions only apply to the workspace they're made on
        signalled.clear()
        self.org.restrict(Org.RESTRICTED_STAFF)
        assert_org(org1_child1, Org.STATUS_ACTIVE)
        self.org.reactivate()
        self.org.suspend(Org.RESTRICTED_STAFF)
        assert_org(org1_child1, Org.STATUS_ACTIVE)
        self.org.reactivate()

        org1_child2.restrict(Org.RESTRICTED_STAFF)
        org1_child2.suspend(Org.RESTRICTED_STAFF)
        assert_org(self.org, Org.STATUS_ACTIVE)
        assert_org(org1_child2, Org.STATUS_SUSPENDED, Org.RESTRICTED_STAFF)
        org1_child2.reactivate()
        assert_org(org1_child2, Org.STATUS_ACTIVE)

        # verifying unflags and verifies only that workspace
        org1_child1.flag()
        org1_child1.verify()
        assert_org(org1_child1, Org.STATUS_ACTIVE)
        self.assertTrue(org1_child1.is_verified)
        self.assertFalse(Org.objects.get(id=self.org.id).is_verified)
        self.assertFalse(Org.objects.get(id=org1_child2.id).is_verified)

        # a flagged org can still be suspended
        self.org.flag()
        self.org.suspend(Org.RESTRICTED_STAFF)

        assert_org(self.org, Org.STATUS_SUSPENDED, Org.RESTRICTED_STAFF)
        self.assertEqual(Org.BLOCKER_SUSPENDED, self.org.write_blocker)
        signalled.clear()

        # a suspension can be given its own reason
        self.org2.suspend(Org.RESTRICTED_STAFF)
        assert_org(self.org2, Org.STATUS_SUSPENDED, Org.RESTRICTED_STAFF)

        # including over the reason for a restriction
        self.org.reactivate()
        self.org.restrict(Org.RESTRICTED_LIMITS, suspends_on=suspends_on)
        self.org.suspend(Org.RESTRICTED_STAFF)
        assert_org(self.org, Org.STATUS_SUSPENDED, Org.RESTRICTED_STAFF)

    @mock_mailroom
    def test_suspend_interrupts_channels(self, mr_mocks):
        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))
        child = self.org.create_new(self.admin, "Child", tzone.utc, as_child=True)

        child_channel = self.create_channel("T", "Child Twilio", "+250785551313", org=child)
        deleted = self.create_channel("T", "Old Twilio", "+250785551314")
        deleted.is_active = False
        deleted.save(update_fields=("is_active",))
        self.create_channel("T", "Org2 Twilio", "+250785551315", org=self.org2)

        org_channels = set(self.org.channels.filter(is_active=True).values_list("id", flat=True))

        def interrupted():
            calls = mr_mocks.calls["channel_interrupt"]
            self.assertTrue(all(c.kwargs == {"reason": "S"} for c in calls))
            ids = {c.args[1].id for c in calls}
            mr_mocks.calls["channel_interrupt"].clear()
            return ids

        # channels are only interrupted once the suspension is committed
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.org.suspend(Org.RESTRICTED_STAFF)
        self.assertEqual(set(), interrupted())

        # a suspension which isn't for billing or limits doesn't apply to children, so neither do the interruptions
        for callback in callbacks:
            callback()
        self.assertEqual(org_channels, interrupted())

        # suspending again doesn't interrupt them again
        with self.captureOnCommitCallbacks(execute=True):
            self.org.suspend(Org.RESTRICTED_STAFF)
        self.assertEqual(set(), interrupted())

        # but a billing suspension cascades, so the children's channels are interrupted too, except those of a child
        # already suspended by staff
        self.org.reactivate()
        suspended_child = self.org.create_new(self.admin, "Suspended", tzone.utc, as_child=True)
        self.create_channel("T", "Suspended Twilio", "+250785551316", org=suspended_child)
        with self.captureOnCommitCallbacks(execute=True):
            suspended_child.suspend(Org.RESTRICTED_STAFF)
        interrupted()

        self.org.restrict(Org.RESTRICTED_BILLING)
        with self.captureOnCommitCallbacks(execute=True):
            self.org.suspend()
        self.assertEqual(org_channels | {child_channel.id}, interrupted())

    def test_suspend_restricted_orgs(self):
        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))
        child = self.org.create_new(self.admin, "Child", tzone.utc, as_child=True)

        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=timezone.now() - timedelta(minutes=5))
        self.org2.restrict(Org.RESTRICTED_LIMITS, suspends_on=timezone.now() + timedelta(days=1))

        # each org is locked while deciding whether to suspend it
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual({"suspended": 1}, suspend_restricted_orgs())

        self.assertTrue(any("FOR UPDATE" in q["sql"] for q in queries.captured_queries))

        for org, status in ((self.org, "S"), (child, "S"), (self.org2, "R")):
            org.refresh_from_db()
            self.assertEqual(status, org.status, f"unexpected status for {org.name}")

        self.assertEqual({"suspended": 0}, suspend_restricted_orgs())

        # an org reactivated after being fetched but before being reached isn't suspended
        self.org.reactivate()
        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=timezone.now() - timedelta(minutes=5))

        real_select_for_update = Org.objects.select_for_update

        def select_for_update(*args, **kwargs):
            Org.objects.filter(id=self.org.id).update(status=Org.STATUS_ACTIVE, status_reason=None, suspends_on=None)
            return real_select_for_update(*args, **kwargs)

        with patch.object(Org.objects, "select_for_update", side_effect=select_for_update):
            self.assertEqual({"suspended": 0}, suspend_restricted_orgs())

        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_ACTIVE, self.org.status)

        # nor is one restricted again in that time for a reason which doesn't lead to suspension
        self.org.restrict(Org.RESTRICTED_BILLING, suspends_on=timezone.now() - timedelta(minutes=5))

        def select_for_update(*args, **kwargs):
            Org.objects.filter(id=self.org.id).update(status_reason=Org.RESTRICTED_STAFF, suspends_on=None)
            return real_select_for_update(*args, **kwargs)

        with patch.object(Org.objects, "select_for_update", side_effect=select_for_update):
            self.assertEqual({"suspended": 0}, suspend_restricted_orgs())

        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_RESTRICTED, self.org.status)

    def test_schedule_deletion(self):
        deletes_on = timezone.now() + timedelta(days=30)

        with self.assertRaises(AssertionError):
            self.org.schedule_deletion(deletes_on)

        self.org.restrict(Org.RESTRICTED_BILLING)
        with self.assertRaises(AssertionError):
            self.org.schedule_deletion(deletes_on)

        self.org.suspend()
        self.org.schedule_deletion(deletes_on)

        self.org.refresh_from_db()
        self.assertEqual(deletes_on, self.org.deletes_on)

        # any change of status cancels it
        self.org.reactivate()

        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_ACTIVE, self.org.status)
        self.assertIsNone(self.org.deletes_on)

        # and only a suspended org can have one
        with self.assertRaises(IntegrityError):
            Org.objects.filter(id=self.org.id).update(deletes_on=deletes_on)

    def test_delete_suspended_orgs(self):
        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))
        child = self.org.create_new(self.admin, "Child", tzone.utc, as_child=True)

        self.org.restrict(Org.RESTRICTED_BILLING)
        self.org.suspend()
        self.org.schedule_deletion(timezone.now() - timedelta(minutes=5))

        self.org2.suspend(Org.RESTRICTED_STAFF)
        self.org2.schedule_deletion(timezone.now() + timedelta(days=1))

        with CaptureQueriesContext(connection) as queries, self.assertLogs("temba.orgs.models", "WARNING") as logs:
            self.assertEqual({"deleted": 1, "skipped": 0, "failed": 0}, delete_suspended_orgs())

        self.assertTrue(any("FOR UPDATE" in q["sql"] for q in queries.captured_queries))
        self.assertEqual(
            [
                f"WARNING:temba.orgs.models:soft deleted 'Child' (#{child.id})",
                f"WARNING:temba.orgs.models:soft deleted 'Nyaruka' (#{self.org.id})",
            ],
            logs.output,
        )

        for org, deleted in ((self.org, True), (child, True), (self.org2, False)):
            org.refresh_from_db()
            self.assertEqual(deleted, org.deleted_on is not None, f"unexpected deletion state for {org.name}")

        self.assertEqual({"deleted": 0, "skipped": 0, "failed": 0}, delete_suspended_orgs())

        # an org reactivated after being fetched but before being reached isn't deleted
        self.org2.schedule_deletion(timezone.now() - timedelta(minutes=5))

        real_select_for_update = Org.objects.select_for_update

        def select_for_update(*args, **kwargs):
            Org.objects.filter(id=self.org2.id).update(status=Org.STATUS_ACTIVE, status_reason=None, deletes_on=None)
            return real_select_for_update(*args, **kwargs)

        with patch.object(Org.objects, "select_for_update", side_effect=select_for_update):
            self.assertEqual({"deleted": 0, "skipped": 0, "failed": 0}, delete_suspended_orgs())

        self.org2.refresh_from_db()
        self.assertIsNone(self.org2.deleted_on)

        # an org with a child which isn't suspended isn't deleted, since the child would be deleted with it
        self.org2.features += [Org.FEATURE_CHILD_ORGS]
        self.org2.save(update_fields=("features",))
        child2 = self.org2.create_new(self.admin, "Child 2", tzone.utc, as_child=True)
        self.org2.suspend(Org.RESTRICTED_STAFF)
        self.org2.schedule_deletion(timezone.now() - timedelta(minutes=5))

        self.assertEqual({"deleted": 0, "skipped": 1, "failed": 0}, delete_suspended_orgs())

        child2.suspend(Org.RESTRICTED_STAFF)
        self.assertEqual({"deleted": 1, "skipped": 0, "failed": 0}, delete_suspended_orgs())

        child2.refresh_from_db()
        self.assertIsNotNone(child2.deleted_on)

        # an org which fails to be deleted doesn't stop the others
        org3 = Org.objects.create(name="Org 3", timezone=tzone.utc, created_by=self.admin, modified_by=self.admin)
        org4 = Org.objects.create(name="Org 4", timezone=tzone.utc, created_by=self.admin, modified_by=self.admin)
        for org, deletes_on in ((org3, timezone.now() - timedelta(days=2)), (org4, timezone.now() - timedelta(days=1))):
            org.suspend(Org.RESTRICTED_STAFF)
            org.schedule_deletion(deletes_on)

        real_soft_delete = Org.soft_delete

        def soft_delete(org, user, **kwargs):
            if org.id == org3.id:
                raise ValueError("boom")
            return real_soft_delete(org, user, **kwargs)

        with patch.object(Org, "soft_delete", soft_delete):
            self.assertEqual({"deleted": 1, "skipped": 0, "failed": 1}, delete_suspended_orgs())

        org3.refresh_from_db()
        org4.refresh_from_db()
        self.assertIsNone(org3.deleted_on)
        self.assertIsNotNone(org4.deleted_on)

    def test_set_flow_languages(self):
        self.org.set_flow_languages(self.admin, ["eng", "fra"])
        self.org.refresh_from_db()
        self.assertEqual(["eng", "fra"], self.org.flow_languages)

        self.org.set_flow_languages(self.admin, ["kin", "eng"])
        self.org.refresh_from_db()
        self.assertEqual(["kin", "eng"], self.org.flow_languages)

        with self.assertRaises(AssertionError):
            self.org.set_flow_languages(self.admin, ["eng", "xyz"])
        with self.assertRaises(AssertionError):
            self.org.set_flow_languages(self.admin, ["eng", "eng"])

    def test_locations_view(self):
        self.setUpLocations()

        settings_url = reverse("orgs.org_workspace")
        country_url = reverse("orgs.org_locations")

        rwanda = AdminBoundary.objects.get(name="Rwanda")

        # can't see this page if not logged in
        self.assertLoginRedirect(self.client.get(country_url))

        # login as admin instead
        self.login(self.admin)
        response = self.client.get(country_url)
        self.assertEqual(200, response.status_code)

        # clear root_location so we can verify the POST sets it
        self.org.root_location = None
        self.org.save(update_fields=("root_location",))

        # save with Rwanda as a country
        self.client.post(country_url, {"root_location": rwanda.id})

        # assert it has changed
        self.org.refresh_from_db()
        self.assertEqual("Rwanda", str(self.org.root_location))
        self.assertEqual("RW", self.org.default_country_code)

        response = self.client.get(settings_url)
        self.assertContains(response, "Rwanda")

        # if location support is disabled in the settings, don't display country formax
        with override_settings(FEATURES=[]):
            response = self.client.get(settings_url)
            self.assertNotContains(response, "Rwanda")

    def test_frame_realtime_context(self):
        self.login(self.admin)

        # the frame hydrates the store with the uuids needed to address user-scoped realtime channels
        response = self.client.get(reverse("msgs.msg_inbox"))
        self.assertContains(response, f'org="{self.org.uuid}"')
        self.assertContains(response, f'user="{self.admin.uuid}"')

        # including on frame renders without the SPA mixin's context
        response = self.client.get(reverse("orgs.org_switch"))
        self.assertContains(response, f'org="{self.org.uuid}"')
        self.assertContains(response, f'user="{self.admin.uuid}"')

    def test_frame_alerts(self):
        inbox_url = reverse("msgs.msg_inbox")

        self.login(self.admin)

        def assert_alerts(title, *, used: tuple = (), not_used: tuple = ()):
            for headers in ({}, {"HTTP_X_TEMBA_SPA": 1}):
                response = self.client.get(inbox_url, **headers)
                self.assertTemplateUsed(response, "org_alerts_include.html")
                for template in used:
                    self.assertTemplateUsed(response, template)
                for template in not_used:
                    self.assertTemplateNotUsed(response, template)

                content = response.content.decode()
                if title:
                    self.assertEqual(1, content.count('class="workspace-alert '))
                    self.assertIn(title, content)

                    # alerts come before the page header
                    self.assertLess(content.index(title), content.index('id="title-text"'))
                else:
                    self.assertNotIn('class="workspace-alert ', content)

        # alerts include is rendered for full page and SPA content loads even with nothing to show
        assert_alerts(
            None,
            used=("org_alerts_extra_include.html",),
            not_used=("org_suspended_include.html", "org_flagged_include.html"),
        )

        self.org.flag()

        assert_alerts(
            "Workspace flagged",
            used=("org_flagged_include.html",),
            not_used=("org_suspended_include.html", "org_alerts_extra_include.html"),
        )

        # suspension takes precedence over flagging
        self.org.suspend()

        assert_alerts(
            "Workspace suspended",
            used=("org_suspended_include.html",),
            not_used=("org_flagged_include.html", "org_alerts_extra_include.html"),
        )

    def test_default_country(self):
        # if root location boundary is set and name is valid country, that has priority
        self.org.root_location = AdminBoundary.create(osm_id="171496", name="Ecuador", level=0)
        self.org.timezone = "Africa/Nairobi"
        self.org.save(update_fields=("root_location", "timezone"))

        self.assertEqual("EC", self.org.default_country.alpha_2)

        del self.org.default_country

        # if country name isn't valid, we'll try timezone
        self.org.root_location.name = "Fantasia"
        self.org.root_location.save(update_fields=("name",))

        self.assertEqual("KE", self.org.default_country.alpha_2)

        del self.org.default_country

        # not all timezones have countries in which case we look at channels
        self.org.timezone = "UTC"
        self.org.save(update_fields=("timezone",))

        self.assertEqual("RW", self.org.default_country.alpha_2)

        del self.org.default_country

        # but if we don't have any channels.. no more backdowns
        self.org.channels.all().delete()

        self.assertIsNone(self.org.default_country)

    @mock_mailroom
    def test_org_flagging_and_suspending(self, mr_mocks):
        self.login(self.admin)

        mark = self.create_contact("Mark", phone="+12065551212")
        flow = self.create_flow("Test")

        def send_broadcast_via_api():
            url = reverse("api.v2.broadcasts")
            data = dict(contacts=[mark.uuid], text="You are a distant cousin to a wealthy person.")
            return self.client.post(
                url + ".json", json.dumps(data), content_type="application/json", HTTP_X_FORWARDED_HTTPS="https"
            )

        def start_flow_via_api():
            url = reverse("api.v2.flow_starts")
            data = dict(flow=flow.uuid, urns=["tel:+250788123123"])
            return self.client.post(
                url + ".json", json.dumps(data), content_type="application/json", HTTP_X_FORWARDED_HTTPS="https"
            )

        start_url = f"{reverse('flows.flow_start', args=[])}?flow={flow.id}"

        def start_flow_via_ui():
            return self.client.post(
                start_url, {"flow": flow.id, "contact_search": get_contact_search(query='uuid="{mark.uuid}"')}
            )

        self.org.flag()
        self.org.refresh_from_db()
        self.assertTrue(self.org.is_flagged)

        expected_message = "Sorry, your workspace is currently flagged. To re-enable starting flows and sending messages, please contact support."

        # while we are flagged, we can't start flows
        response = start_flow_via_ui()
        self.assertFormError(response.context["form"], "contact_search", [expected_message])

        response = send_broadcast_via_api()
        self.assertContains(response, expected_message, status_code=400)

        response = start_flow_via_api()
        self.assertContains(response, expected_message, status_code=400)

        # unflag org and restrict it instead
        self.org.unflag()
        self.org.restrict(Org.RESTRICTED_STAFF)

        expected_message = "Sorry, your workspace is currently restricted. To re-enable starting flows and sending messages, please contact support."

        response = start_flow_via_ui()
        self.assertFormError(response.context["form"], "contact_search", [expected_message])

        response = send_broadcast_via_api()
        self.assertContains(response, expected_message, status_code=400)

        response = start_flow_via_api()
        self.assertContains(response, expected_message, status_code=400)

        response = self.client.get(reverse("msgs.msg_inbox"))
        self.assertContains(response, "Workspace restricted")

        # and then suspend it
        self.org.suspend()

        expected_message = "Sorry, your workspace is currently suspended. To re-enable starting flows and sending messages, please contact support."

        # we also can't start flows
        response = start_flow_via_ui()
        self.assertFormError(response.context["form"], "contact_search", [expected_message])

        response = send_broadcast_via_api()
        self.assertContains(response, expected_message, status_code=400)

        response = start_flow_via_api()
        self.assertContains(response, expected_message, status_code=400)

        # check our inbox page
        response = self.client.get(reverse("msgs.msg_inbox"))
        self.assertContains(response, "Workspace suspended")

        # still no messages or flow starts
        self.assertEqual(Msg.objects.all().count(), 0)
        self.assertEqual(mr_mocks.calls["flow_start"], [])

        # unsuspend our org and start a flow
        self.org.reactivate()

        start_flow_via_ui()

        self.assertEqual(len(mr_mocks.calls["flow_start"]), 1)

    def test_resthooks(self):
        resthook_url = reverse("orgs.org_resthooks")

        # no hitting this page without auth
        response = self.client.get(resthook_url)
        self.assertLoginRedirect(response)

        self.login(self.admin)

        # get our resthook management page
        response = self.client.get(resthook_url)

        # shouldn't have any resthooks listed yet
        self.assertFalse(response.context["current_resthooks"])

        # try to create one with name that's too long
        response = self.client.post(resthook_url, {"new_slug": "x" * 100})
        self.assertFormError(
            response.context["form"], "new_slug", "Ensure this value has at most 50 characters (it has 100)."
        )

        # now try to create with valid name/slug
        response = self.client.post(resthook_url, {"new_slug": "mother-registration "})
        self.assertEqual(302, response.status_code)

        # should now have a resthook
        mother_reg = Resthook.objects.get()
        self.assertEqual(mother_reg.slug, "mother-registration")
        self.assertEqual(mother_reg.org, self.org)
        self.assertEqual(mother_reg.created_by, self.admin)

        # fetch our read page, should have have our resthook
        response = self.client.get(resthook_url)
        self.assertEqual(
            [{"field": f"resthook_{mother_reg.id}", "resthook": mother_reg}],
            list(response.context["current_resthooks"]),
        )

        # let's try to create a repeat, should fail due to duplicate slug
        response = self.client.post(resthook_url, {"new_slug": "Mother-Registration"})
        self.assertFormError(response.context["form"], "new_slug", "This event name has already been used.")

        # add a subscriber
        subscriber = mother_reg.add_subscriber("http://foo", self.admin)

        # finally, let's remove that resthook
        self.client.post(resthook_url, {"resthook_%d" % mother_reg.id: "checked"})

        mother_reg.refresh_from_db()
        self.assertIsNotNone(mother_reg.deleted_on)

        subscriber.refresh_from_db()
        self.assertFalse(subscriber.is_active)

        # no more resthooks!
        response = self.client.get(resthook_url)
        self.assertEqual([], list(response.context["current_resthooks"]))

    def test_org_get_limit(self):
        self.assertEqual(self.org.get_limit(Org.LIMIT_FIELDS), 250)
        self.assertEqual(self.org.get_limit(Org.LIMIT_GROUPS), 250)
        self.assertEqual(self.org.get_limit(Org.LIMIT_GLOBALS), 250)
        self.assertEqual(self.org.get_limit(Org.LIMIT_CONTACTS), 10_000_000)
        self.assertEqual(self.org.get_limit(Org.LIMIT_FLOWS), 10_000)

        self.org.limits = dict(fields=500, groups=500, contacts=100_000)
        self.org.save(update_fields=("limits",))

        self.assertEqual(self.org.get_limit(Org.LIMIT_FIELDS), 500)
        self.assertEqual(self.org.get_limit(Org.LIMIT_GROUPS), 500)
        self.assertEqual(self.org.get_limit(Org.LIMIT_GLOBALS), 250)
        self.assertEqual(self.org.get_limit(Org.LIMIT_CONTACTS), 100_000)
        self.assertEqual(self.org.get_limit(Org.LIMIT_FLOWS), 10_000)

    def test_org_api_rates(self):
        self.assertEqual(self.org.api_rates, {})

        self.org.api_rates = {"v2.contacts": "10000/hour"}
        self.org.save(update_fields=("api_rates",))

        self.assertEqual(self.org.api_rates, {"v2.contacts": "10000/hour"})

    def test_child_management(self):
        # error if an org without this feature tries to create a child
        with self.assertRaises(AssertionError):
            self.org.create_new(self.admin, "Sub Org", self.org.timezone, as_child=True)

        # enable feature and try again
        self.org.features = [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))

        sub_org = self.org.create_new(self.admin, "Sub Org", self.org.timezone, as_child=True)

        # we should be linked to our parent
        self.assertEqual(self.org, sub_org.parent)
        self.assertEqual(self.admin, sub_org.created_by)

        # default values should be the same as parent
        self.assertEqual(self.org.timezone, sub_org.timezone)

    @patch("temba.orgs.models.Org.import_app")
    def test_create_sample_flows(self, mock_import_app):
        with tempfile.TemporaryDirectory() as static_dir:
            # a static dir without its own samples falls back to the bundled ones
            with override_settings(STATICFILES_DIRS=(static_dir, *settings.STATICFILES_DIRS)):
                self.org.create_sample_flows("https://example.com")

            definition = mock_import_app.call_args[0][0]
            self.assertIn("Sample Flow - Order Status Checker", [f["name"] for f in definition["flows"]])

            # but if it has its own, they take precedence
            examples_dir = Path(static_dir) / "examples"
            examples_dir.mkdir()
            (examples_dir / "sample_flows.json").write_text('{"version": "13", "flows": [], "site": "{{API_URL}}"}')

            with override_settings(STATICFILES_DIRS=(static_dir, *settings.STATICFILES_DIRS)):
                self.org.create_sample_flows("https://example.com")

            mock_import_app.assert_called_with(
                {"version": "13", "flows": [], "site": "https://example.com"}, self.admin
            )

        with patch("django.contrib.staticfiles.finders.find", return_value=None):
            with self.assertRaises(AssertionError):
                self.org.create_sample_flows("https://example.com")

    @patch("temba.orgs.tasks.perform_export.delay")
    def test_restart_stalled_exports(self, mock_org_export_task):
        mock_org_export_task.return_value = None

        message_export1 = MessageExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)
        message_export1.status = Export.STATUS_FAILED
        message_export1.save(update_fields=("status",))

        message_export2 = MessageExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)
        message_export2.status = Export.STATUS_COMPLETE
        message_export2.save(update_fields=("status",))

        MessageExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)

        results_export1 = ResultsExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)
        results_export1.status = Export.STATUS_FAILED
        results_export1.save(update_fields=("status",))

        results_export2 = ResultsExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)
        results_export2.status = Export.STATUS_COMPLETE
        results_export2.save(update_fields=("status",))

        ResultsExport.create(org=self.org, user=self.admin, start_date=None, end_date=None)

        contact_export1 = ContactExport.create(org=self.org, user=self.admin)
        contact_export1.status = Export.STATUS_FAILED
        contact_export1.save(update_fields=("status",))
        contact_export2 = ContactExport.create(org=self.org, user=self.admin)
        contact_export2.status = Export.STATUS_COMPLETE
        contact_export2.save(update_fields=("status",))
        ContactExport.create(org=self.org, user=self.admin)

        two_hours_ago = timezone.now() - timedelta(hours=2)

        Export.objects.all().update(modified_on=two_hours_ago)

        restart_stalled_exports()

        self.assertEqual(3, mock_org_export_task.call_count)


class OrgDeleteTest(TembaTest):
    def create_content(self, org, user) -> list:
        # add child workspaces
        org.features = [Org.FEATURE_CHILD_ORGS]
        org.save(update_fields=("features",))
        org.create_new(user, "Child 1", "Africa/Kigali", as_child=True)
        org.create_new(user, "Child 2", "Africa/Kigali", as_child=True)

        content = []

        def add(obj):
            content.append(obj)
            return obj

        channels = self._create_channel_content(org, add)
        contacts, fields, groups = self._create_contact_content(org, add)
        flows = self._create_flow_content(org, user, channels, contacts, groups, add)
        labels = self._create_message_content(org, user, channels, contacts, groups, add)
        self._create_campaign_content(org, user, fields, groups, flows, contacts, add)
        self._create_ticket_content(org, user, contacts, flows, add)
        self._create_export_content(org, user, flows, groups, fields, labels, add)
        self._create_archive_content(org, add)
        self._create_tally_content(org, add)

        # flag org to generate incident and notifications
        org.flag()
        org.unflag()
        for incident in org.incidents.all():
            add(incident)

        return content

    def _create_channel_content(self, org, add) -> tuple:
        channel1 = add(self.create_channel("TG", "Telegram", "+250785551212", org=org))
        channel2 = add(self.create_channel("A", "Android", "+1234567890", org=org))
        add(ChannelDisconnectedIncidentType.get_or_create(channel2))
        add(
            HTTPLog.objects.create(
                org=org, channel=channel2, log_type=HTTPLog.WEBHOOK_CALLED, request_time=10, is_error=False
            )
        )

        return (channel1, channel2)

    def _create_flow_content(self, org, user, channels, contacts, groups, add) -> tuple:
        flow1 = add(self.create_flow("Registration", org=org))
        flow2 = add(self.create_flow("Goodbye", org=org))

        start1 = add(FlowStart.objects.create(org=org, flow=flow1))
        add(FlowStartCount.objects.create(start=start1, count=1))
        add(flow1.tallies.create(scope="segment:foo", count=1))

        add(
            Trigger.create(
                org,
                user,
                flow=flow1,
                trigger_type=Trigger.TYPE_KEYWORD,
                keywords=["color"],
                match_type=Trigger.MATCH_FIRST_WORD,
                groups=groups,
            )
        )
        add(
            Trigger.create(
                org,
                user,
                flow=flow1,
                trigger_type=Trigger.TYPE_NEW_CONVERSATION,
                channel=channels[0],
                groups=groups,
            )
        )
        session1 = FlowSession.objects.create(
            uuid=uuid4(),
            contact_uuid=contacts[0].uuid,
            current_flow_uuid=flow1.uuid,
            status=FlowSession.STATUS_WAITING,
            output={"status": "waiting"},
        )
        add(
            FlowRun.objects.create(
                org=org,
                flow=flow1,
                contact=contacts[0],
                session_uuid=session1.uuid,
                status=FlowRun.STATUS_COMPLETED,
                exited_on=timezone.now(),
            )
        )
        contacts[0].current_flow_uuid = flow1.uuid
        contacts[0].save(update_fields=("current_flow_uuid",))

        flow_label1 = add(FlowLabel.create(org, user, "Cool Flows"))
        flow_label2 = add(FlowLabel.create(org, user, "Crazy Flows"))
        flow1.labels.add(flow_label1)
        flow2.labels.add(flow_label2)

        global1 = add(Global.get_or_create(org, user, "org_name", "Org Name", "Acme Ltd"))
        flow1.global_dependencies.add(global1)

        llm1 = add(LLM.create(org, user, OpenAIType(), "gpt-5.4-mini", "GPT-4", {}))
        flow1.llm_dependencies.add(llm1)

        resthook = add(Resthook.get_or_create(org, "registration", user))
        resthook.subscribers.create(target_url="http://foo.bar", created_by=user, modified_by=user)

        add(WebHookEvent.objects.create(org=org, resthook=resthook, data={}))
        add(
            HTTPLog.objects.create(
                flow=flow1,
                url="http://org2.bar/zap",
                request="GET /zap",
                response=" OK 200",
                is_error=False,
                log_type=HTTPLog.WEBHOOK_CALLED,
                request_time=10,
                org=org,
            )
        )

        template = add(
            self.create_template(
                "hello",
                [
                    TemplateTranslation(
                        channel=channels[0],
                        locale="eng-US",
                        status=TemplateTranslation.STATUS_APPROVED,
                        external_id="1234",
                        external_locale="en_US",
                    )
                ],
                org=org,
            )
        )
        flow1.template_dependencies.add(template)

        return (flow1, flow2)

    def _create_contact_content(self, org, add) -> tuple[tuple]:
        contact1 = add(self.create_contact("Bob", phone="+5931234111111", org=org))
        contact2 = add(self.create_contact("Jim", phone="+5931234222222", org=org))

        field1 = add(self.create_field("age", "Age", org=org))
        field2 = add(self.create_field("joined", "Joined", value_type=ContactField.TYPE_DATETIME, org=org))

        group1 = add(self.create_group("Adults", query="age >= 18", org=org))
        group2 = add(self.create_group("Testers", contacts=[contact1, contact2], org=org))

        # create a contact import
        group3 = add(self.create_group("Imported", contacts=[], org=org))
        imp = ContactImport.objects.create(
            org=self.org, group=group3, mappings={}, num_records=0, created_by=self.admin
        )
        ContactImportBatch.objects.create(contact_import=imp, specs={}, record_start=0, record_end=0)

        contact1.set_note(self.admin, "this guy for real?")

        return (contact1, contact2), (field1, field2), (group1, group2, group3)

    def _create_message_content(self, org, user, channels, contacts, groups, add) -> tuple:
        msg1 = add(self.create_incoming_msg(contact=contacts[0], text="hi", channel=channels[0]))
        add(self.create_outgoing_msg(contact=contacts[0], text="cool story", channel=channels[0]))
        add(self.create_outgoing_msg(contact=contacts[0], text="synced", channel=channels[1]))

        add(self.create_broadcast(user, {"eng": {"text": "Announcement"}}, contacts=contacts, groups=groups, org=org))

        scheduled = add(
            self.create_broadcast(
                user,
                {"eng": {"text": "Reminder"}},
                contacts=contacts,
                groups=groups,
                org=org,
                schedule=Schedule.create(org, timezone.now(), Schedule.REPEAT_DAILY),
            )
        )
        add(
            self.create_broadcast(
                user, {"eng": {"text": "Reminder"}}, contacts=contacts, groups=groups, org=org, parent=scheduled
            )
        )

        label1 = add(self.create_label("Spam", org=org))
        label2 = add(self.create_label("Important", org=org))

        label1.toggle_label([msg1], add=True)
        label2.toggle_label([msg1], add=True)

        return (label1, label2)

    def _create_campaign_content(self, org, user, fields, groups, flows, contacts, add):
        campaign = add(Campaign.create(org, user, "Reminders", groups[0]))
        event1 = add(
            CampaignEvent.create_flow_event(
                org, user, campaign, fields[1], offset=1, unit="W", flow=flows[0], delivery_hour="13"
            )
        )
        add(
            ContactFire.objects.create(
                org=org, contact=contacts[0], fire_type="C", scope=str(event1.id), fire_on=timezone.now()
            )
        )

    def _create_ticket_content(self, org, user, contacts, flows, add):
        topic = add(Topic.create(org, user, "Spam"))
        add(self.create_ticket(contacts[0], topic))
        add(self.create_ticket(contacts[0], opened_in=flows[0], closed_on=timezone.now()))
        team = add(Team.create(org, user, "Spam Only", topics=[topic]))
        Invitation.create(org, user, "newagent@textit.com", OrgRole.AGENT, team=team)

        add(Shortcut.create(org, user, "Interested", "We're interested"))

        # a website source with a crawled page (url set, no stored file)
        website = add(KnowledgeSource.create_website(org, user, "Nyaruka", "https://nyaruka.com"))
        page = add(
            KnowledgeItem.objects.create(
                source=website, name="Home", url="https://nyaruka.com/", content_type="text/html", size=1024
            )
        )
        add(
            KnowledgeChunk.objects.create(
                source=website, item_key=page.uuid, item_name=page.name, text="welcome", embedding=[0.0] * 384
            )
        )

        # a document set with an uploaded file (path set, no url) - the path is a key that never existed since
        # deleting a missing key is a no-op
        docs = add(KnowledgeSource.create_documents(org, user, "Guides"))
        doc = add(
            KnowledgeItem.objects.create(
                source=docs,
                name="guide.txt",
                path=f"orgs/{org.id}/knowledge/{docs.uuid}/guide.txt",
                content_type="text/plain",
                size=5,
                created_by=user,
            )
        )
        add(
            KnowledgeChunk.objects.create(
                source=docs, item_key=doc.uuid, item_name=doc.name, text="hello", embedding=[0.0] * 384
            )
        )

        # a nested article with an image on the org's system helpdesk source
        helpdesk = org.sources.get(source_type=KnowledgeSource.TYPE_HELPDESK)
        article = add(
            Article.objects.create(source=helpdesk, title="Flows", slug="flows", created_by=user, modified_by=user)
        )
        add(
            Article.objects.create(
                source=helpdesk, parent=article, title="Nodes", slug="nodes", created_by=user, modified_by=user
            )
        )
        add(
            ArticleImage.objects.create(
                article=article,
                name="shot1.png",
                path=f"orgs/{org.id}/knowledge/{helpdesk.uuid}/articles/{article.uuid}/shot1.png",
                content_type="image/png",
                size=3,
                created_by=user,
            )
        )

    def _create_export_content(self, org, user, flows, groups, fields, labels, add):
        results = add(
            ResultsExport.create(
                org,
                user,
                start_date=date.today(),
                end_date=date.today(),
                flows=flows,
                with_fields=fields,
                with_groups=groups,
                responded_only=True,
                extra_urns=(),
            )
        )
        ExportFinishedNotificationType.create(results)

        contacts = add(ContactExport.create(org, user, group=groups[0]))
        ExportFinishedNotificationType.create(contacts)

        messages = add(MessageExport.create(org, user, start_date=date.today(), end_date=date.today(), label=labels[0]))
        ExportFinishedNotificationType.create(messages)

        tickets = add(
            TicketExport.create(
                org, user, start_date=date.today(), end_date=date.today(), with_groups=groups, with_fields=fields
            )
        )
        ExportFinishedNotificationType.create(tickets)

    def _create_archive_content(self, org, add):
        daily = add(self.create_archive(Archive.TYPE_MSG, Archive.PERIOD_DAILY, timezone.now(), [{"id": 1}], org=org))
        add(
            self.create_archive(
                Archive.TYPE_MSG, Archive.PERIOD_MONTHLY, timezone.now(), [{"id": 1}], rollup_of=(daily,), org=org
            )
        )

        # extra S3 file in archive dir
        Archive.storage().save(f"{org.id}/extra_file.json", io.StringIO("[]"))

    def _create_tally_content(self, org, add):
        add(org.org_tallies.create(scope="foo", count=1))
        add(org.org_tallies.create(scope="foo@2026-11-02", count=1, expires_on=date(2027, 11, 2)))

    def _exists(self, obj) -> bool:
        return obj._meta.model.objects.filter(pk=obj.pk).exists()

    def assertOrgActive(self, org, org_content=()):
        org.refresh_from_db()

        self.assertIsNone(org.deleted_on)
        self.assertIsNone(org.purged_on)

        for o in org_content:
            self.assertTrue(self._exists(o), f"{repr(o)} should still exist")

    def assertOrgSoftDeleted(self, org, org_content=()):
        org.refresh_from_db()

        self.assertIsNotNone(org.deleted_on)
        self.assertIsNone(org.purged_on)

        for o in org_content:
            self.assertTrue(self._exists(o), f"{repr(o)} should still exist")

    def assertOrgDeleted(self, org, org_content=()):
        org.refresh_from_db()

        self.assertEqual({}, org.config)
        self.assertIsNotNone(org.deleted_on)
        self.assertIsNotNone(org.purged_on)

        for o in org_content:
            self.assertFalse(self._exists(o), f"{repr(o)} shouldn't still exist")

    def assertUserActive(self, user):
        user.refresh_from_db()

        self.assertTrue(user.is_active)
        self.assertNotEqual("", user.password)

    def assertUserReleased(self, user):
        user.refresh_from_db()

        self.assertFalse(user.is_active)
        self.assertEqual("", user.password)

    @mock_mailroom
    def test_soft_delete_and_delete(self, mr_mocks):
        org1_content = self.create_content(self.org, self.admin)
        org2_content = self.create_content(self.org2, self.admin2)

        org1_child1 = self.org.children.get(name="Child 1")
        org1_child2 = self.org.children.get(name="Child 2")

        # add editor to second org as agent
        self.org2.add_user(self.editor, OrgRole.AGENT)

        # add a user as an explicit member of first org only but who is also a group admin of second org
        group_admin = self.create_user("gad@textit.com")
        self.org.add_user(group_admin, OrgRole.ADMINISTRATOR)
        self.create_admin_group("Global Admins", orgs=[self.org2], users=[group_admin])

        # can't delete an org that wasn't previously soft deleted
        with self.assertRaises(AssertionError):
            self.org.delete()

        self.assertOrgActive(self.org, org1_content)
        self.assertOrgActive(self.org2, org2_content)

        with self.assertLogs("temba.orgs.models", "WARNING") as logs:
            self.org.soft_delete(self.customer_support)

        self.assertEqual(
            [
                f"WARNING:temba.orgs.models:soft deleted 'Child 1' (#{org1_child1.id})",
                f"WARNING:temba.orgs.models:soft deleted 'Child 2' (#{org1_child2.id})",
                f"WARNING:temba.orgs.models:soft deleted 'Nyaruka' (#{self.org.id})",
            ],
            logs.output,
        )

        # org and its children should be marked for deletion
        self.assertOrgSoftDeleted(self.org, org1_content)
        self.assertOrgSoftDeleted(org1_child1)
        self.assertOrgSoftDeleted(org1_child2)
        self.assertOrgActive(self.org2, org2_content)

        self.assertUserReleased(self.admin)
        self.assertUserActive(self.editor)  # because they're also in org #2
        self.assertUserReleased(self.agent)
        self.assertUserReleased(self.admin)
        self.assertUserActive(self.admin2)
        self.assertUserActive(group_admin)  # because they still have access to org #2

        purge_deleted_orgs()

        self.assertOrgSoftDeleted(
            self.org, org1_content
        )  # deletion hasn't occurred yet because soft deleting was too soon
        self.assertOrgSoftDeleted(org1_child1)
        self.assertOrgSoftDeleted(org1_child2)
        self.assertOrgActive(self.org2, org2_content)

        # make it look like deleted orgs were soft deleted over a week ago
        Org.objects.exclude(deleted_on=None).update(deleted_on=F("deleted_on") - timedelta(days=8))

        # a membership added after soft deletion shouldn't block deletion of the team it references
        self.org.add_user(self.agent, OrgRole.AGENT, team=Team.objects.get(org=self.org, name="Spam Only"))

        purge_deleted_orgs()

        self.assertOrgDeleted(self.org, org1_content)
        self.assertFalse(self.org.users.exists())
        self.assertOrgDeleted(org1_child1)
        self.assertOrgDeleted(org1_child2)
        self.assertOrgActive(self.org2, org2_content)

        # only org 2 files left in S3
        for archive in self.org2.archives.all():
            self.assertTrue(Archive.storage().exists(archive.get_storage_location()[1]))

        self.assertTrue(Archive.storage().exists(f"{self.org2.id}/extra_file.json"))
        self.assertFalse(Archive.storage().exists(f"{self.org.id}/extra_file.json"))

        # check we've initiated search de-indexing for all deleted orgs
        self.assertEqual({org1_child1, org1_child2, self.org}, {c.args[0] for c in mr_mocks.calls["org_deindex"]})

        # we don't actually delete org objects but at this point there should be no related fields preventing that
        Model.delete(org1_child1)
        Model.delete(org1_child2)
        Model.delete(self.org)

        # soft deleting an already deleted org won't do anything
        prev_deleted_on = self.org.deleted_on
        self.org.soft_delete(self.customer_support)
        self.assertEqual(prev_deleted_on, self.org.deleted_on)


class AnonOrgTest(TembaTest):
    """
    Tests the case where our organization is marked as anonymous, that is the phone numbers are masked
    for users.
    """

    def setUp(self):
        super().setUp()

        self.org.is_anon = True
        self.org.save(update_fields=("is_anon",))

    def test_contacts(self):
        contact = self.create_contact(None, phone="+250788123123")
        self.login(self.admin)

        # the contact list renders the temba-contact-list component in anon mode, which masks URNs itself
        response = self.client.get(reverse("contacts.contact_list"))
        self.assertContains(response, "anon")
        self.assertNotContains(response, "788 123 123")

        # the contact read page is server-rendered, so it masks the URN itself
        response = self.client.get(reverse("contacts.contact_read", args=[contact.uuid]))
        self.assertNotContains(response, "788 123 123")
        self.assertContains(response, contact.ref)

        # the message lists fetch from the internal API, whose URN masking is covered in temba/api/internal/tests.py
        response = self.client.get(reverse("msgs.msg_inbox"))
        self.assertNotContains(response, "788 123 123")
