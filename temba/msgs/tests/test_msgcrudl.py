from datetime import date, timedelta
from unittest.mock import call

from django.urls import reverse
from django.utils import timezone

from temba.msgs.models import Broadcast, MessageExport, Msg
from temba.orgs.models import Export, Org
from temba.tests import CRUDLTestMixin, TembaTest, mock_mailroom
from temba.utils.views.mixins import TEMBA_MENU_SELECTION


class MsgCRUDLTest(TembaTest, CRUDLTestMixin):
    def test_menu(self):
        menu_url = reverse("msgs.msg_menu")

        contact = self.create_contact("Joe Blow", phone="+250788000001")
        spam = self.create_label("Spam")
        msg1 = self.create_incoming_msg(contact, "Hi")
        spam.toggle_label([msg1], add=True)

        self.assertRequestDisallowed(menu_url, [None, self.operator])
        self.assertPageMenu(
            menu_url,
            self.admin,
            [
                "Inbox (1)",
                "Handled (0)",
                "Archived (0)",
                "Outbox (0)",
                "Sent (0)",
                "Failed (0)",
                "Scheduled (0)",
                "Broadcasts",
                "Templates",
                "Calls (0)",
                ("Labels", ["Spam (1)"]),
            ],
        )

    def test_inbox(self):
        contact1 = self.create_contact("Joe Blow", phone="+250788000001")
        contact2 = self.create_contact("Frank", phone="+250788000002")
        msg1 = self.create_incoming_msg(contact1, "message number 1")
        msg2 = self.create_incoming_msg(contact1, "message number 2")
        msg3 = self.create_incoming_msg(contact2, "message number 3")
        self.create_incoming_msg(contact2, "message number 4")
        msg5 = self.create_incoming_msg(contact2, "message number 5", archived=True)
        self.create_incoming_msg(contact2, "message number 6", status=Msg.STATUS_PENDING)

        inbox_url = reverse("msgs.msg_inbox")

        self.login(self.admin)

        # the temba-msg-list component fetches messages itself so rendering the page shouldn't hit the msgs table
        # or folder counts
        with self.assertNumQueries(7):
            self.client.get(inbox_url)

        self.assertRequestDisallowed(inbox_url, [None, self.operator])
        response = self.assertListFetch(inbox_url, [self.editor, self.admin])
        self.assertContains(response, "temba-msg-list")
        self.assertEqual("/api/internal/messages.json?folder=inbox", response.context["list_url"])

        # incoming folders opt into search
        self.assertTrue(response.context["list_searchable"])
        self.assertContains(response, "searchable")

        # admins can view channel logs so the component is told to link to them
        self.assertIn("list_logs_after", response.context)
        self.assertContains(response, "show-logs-after")

        response = self.requestView(inbox_url, self.editor)
        self.assertNotIn("list_logs_after", response.context)
        self.assertNotContains(response, "show-logs-after")

        # the label bulk action carries the create affordance for viewers who can create labels
        new_actions = {a["key"]: a for a in response.context["list_bulk_actions"]}
        self.assertTrue(new_actions["label"]["allowCreate"])

        # check that we have the appropriate bulk actions
        self.assertBulkActions(response, ["label", "archive"])

        # error response if search query too long
        self.assertListFetch(inbox_url + "?search=" + "x" * 1001, [self.editor], status=413)

        # add some labels
        label1 = self.create_label("label1")
        self.create_label("label2")
        label3 = self.create_label("label3")

        # editors can label messages - the component posts both the messages and the label by uuid
        response = self.requestView(
            inbox_url,
            self.editor,
            post_data={
                "action": "label",
                "objects": [str(msg1.uuid), str(msg2.uuid)],
                "label": str(label1.uuid),
                "add": True,
            },
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({msg1, msg2}, set(label1.msgs.all()))

        # and remove labels
        self.requestView(
            inbox_url,
            self.editor,
            post_data={"action": "label", "objects": [str(msg2.uuid)], "label": str(label1.uuid), "add": False},
        )
        self.assertEqual({msg1}, set(label1.msgs.all()))

        # can't label without a label object
        response = self.requestView(
            inbox_url,
            self.editor,
            post_data={"action": "label", "objects": [str(msg2.uuid)], "add": False},
        )
        self.assertEqual({msg1}, set(label1.msgs.all()))

        # a label posted by id is rejected
        self.requestView(
            inbox_url,
            self.admin,
            post_data={
                "action": "label",
                "objects": [str(msg1.uuid), str(msg2.uuid), str(msg3.uuid)],
                "label": label3.id,
                "add": True,
            },
        )
        self.assertEqual(set(), set(label3.msgs.all()))

        self.requestView(
            inbox_url,
            self.admin,
            post_data={
                "action": "label",
                "objects": [str(msg1.uuid), str(msg2.uuid), str(msg3.uuid)],
                "label": str(label3.uuid),
                "add": True,
            },
        )
        self.assertEqual({msg1}, set(label1.msgs.all()))
        self.assertEqual({msg1, msg2, msg3}, set(label3.msgs.all()))

        # test archiving a msg
        self.client.post(inbox_url, {"action": "archive", "objects": str(msg1.uuid)})
        self.assertEqual({msg1, msg5}, set(Msg.objects.filter(folder=Msg.FOLDER_ARCHIVED)))

        # archiving doesn't remove labels
        msg1.refresh_from_db()
        self.assertEqual({label1, label3}, set(msg1.labels.all()))

        self.assertContentMenu(inbox_url, self.editor, ["Send", "New Label", "Export"])
        self.assertContentMenu(inbox_url, self.admin, ["Send", "New Label", "Export"])

    def test_flows(self):
        flow = self.create_flow("Test")
        contact1 = self.create_contact("Joe Blow", phone="+250788000001")
        self.create_incoming_msg(contact1, "test 1", status="H", flow=flow)
        self.create_incoming_msg(contact1, "test 2", status="H", flow=flow)
        self.create_incoming_msg(contact1, "test 3", status="H", flow=None)
        self.create_incoming_msg(contact1, "test 4", status="P", flow=None)

        flows_url = reverse("msgs.msg_flow")

        # check query count
        self.login(self.admin)
        with self.assertNumQueries(7):
            self.client.get(flows_url)

        self.assertRequestDisallowed(flows_url, [None, self.operator])
        response = self.assertListFetch(flows_url, [self.editor, self.admin])

        self.assertBulkActions(response, ["label", "archive"])

    @mock_mailroom
    def test_archived(self, mr_mocks):
        contact1 = self.create_contact("Joe Blow", phone="+250788000001")
        contact2 = self.create_contact("Frank", phone="+250788000002")
        msg1 = self.create_incoming_msg(contact1, "message number 1", archived=True)
        msg2 = self.create_incoming_msg(contact1, "message number 2", archived=True)
        msg3 = self.create_incoming_msg(contact2, "message number 3", archived=True)
        self.create_incoming_msg(contact2, "message number 4", visibility=Msg.VISIBILITY_DELETED_BY_USER)
        self.create_incoming_msg(contact2, "message number 5", status=Msg.STATUS_PENDING)

        archived_url = reverse("msgs.msg_archived")

        # check query count
        self.login(self.admin)
        with self.assertNumQueries(7):
            self.client.get(archived_url)

        self.assertRequestDisallowed(archived_url, [None, self.operator])
        response = self.assertListFetch(archived_url + "?refresh=10000", [self.editor, self.admin])
        self.assertBulkActions(response, ["restore", "label", "delete"])

        # editors can restore messages
        response = self.requestView(
            archived_url, self.editor, post_data={"action": "restore", "objects": [str(msg1.uuid)]}
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({msg2, msg3}, set(Msg.objects.filter(folder=Msg.FOLDER_ARCHIVED)))

        # can also delete messages
        response = self.requestView(
            archived_url, self.admin, post_data={"action": "delete", "objects": [str(msg2.uuid)]}
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual([call(self.org, self.admin, [msg2])], mr_mocks.calls["msg_delete"])

    def test_outbox(self):
        contact1 = self.create_contact("", phone="+250788382382")
        contact2 = self.create_contact("Joe Blow", phone="+250788000001")
        contact3 = self.create_contact("Frank Blow", phone="+250788000002")

        # create a single message broadcast that's sent but it's message is still not sent
        broadcast1 = self.create_broadcast(
            self.admin,
            {"eng": {"text": "How is it going?"}},
            contacts=[contact1],
            status=Broadcast.STATUS_COMPLETED,
            msg_status=Msg.STATUS_INITIALIZING,
        )
        broadcast1.msgs.get()

        outbox_url = reverse("msgs.msg_outbox")

        # check query count
        self.login(self.admin)
        with self.assertNumQueries(7):
            self.client.get(outbox_url)

        self.assertRequestDisallowed(outbox_url, [None, self.operator])
        response = self.assertListFetch(outbox_url, [self.editor, self.admin])
        self.assertBulkActions(response, [])

        # outgoing folders don't
        self.assertFalse(response.context["list_searchable"])
        self.assertNotContains(response, "searchable")

        # create another broadcast this time with 3 messages
        contact4 = self.create_contact("Kevin", phone="+250788000003")
        group = self.create_group("Testers", contacts=[contact2, contact3])
        broadcast2 = self.create_broadcast(
            self.admin,
            {"eng": {"text": "kLab is awesome"}},
            contacts=[contact4],
            groups=[group],
            msg_status=Msg.STATUS_QUEUED,
        )
        broadcast2.msgs.order_by("-id")

        self.assertListFetch(outbox_url, [self.admin])

    def test_sent(self):
        contact1 = self.create_contact("Joe Blow", phone="+250788000001")
        contact2 = self.create_contact("Frank Blow", phone="+250788000002")
        self.create_outgoing_msg(contact1, "Hi 1", status="W", sent_on=timezone.now() - timedelta(hours=1))
        self.create_outgoing_msg(contact1, "Hi 2", status="S", sent_on=timezone.now() - timedelta(hours=3))
        self.create_outgoing_msg(contact2, "Hi 3", status="D", sent_on=timezone.now() - timedelta(hours=2))

        sent_url = reverse("msgs.msg_sent")

        # check query count
        self.login(self.admin)
        with self.assertNumQueries(7):
            self.client.get(sent_url)

        self.assertRequestDisallowed(sent_url, [None, self.operator])
        response = self.assertListFetch(sent_url, [self.editor, self.admin])

        self.assertFalse(response.context["list_searchable"])
        self.assertNotContains(response, "searchable")

    @mock_mailroom
    def test_failed(self, mr_mocks):
        contact1 = self.create_contact("Joe Blow", phone="+250788000001")
        self.create_outgoing_msg(contact1, "message number 1", status="F")

        failed_url = reverse("msgs.msg_failed")

        # create broadcast and fail the only message
        broadcast = self.create_broadcast(self.admin, {"eng": {"text": "message number 2"}}, contacts=[contact1])
        broadcast.get_messages().update(status="F", folder=Msg.FOLDER_FAILED)
        msg2 = broadcast.get_messages()[0]

        # message without a broadcast
        self.create_outgoing_msg(contact1, "messsage number 3", status="F")

        # check query count
        self.login(self.admin)
        with self.assertNumQueries(7):
            self.client.get(failed_url)

        self.assertRequestDisallowed(failed_url, [None, self.operator])
        response = self.assertListFetch(failed_url, [self.editor, self.admin])

        self.assertBulkActions(response, ["resend"])
        self.assertFalse(response.context["list_searchable"])
        self.assertNotContains(response, "searchable")

        # resend some messages
        self.client.post(failed_url, {"action": "resend", "objects": [str(msg2.uuid)]})

        self.assertEqual([call(self.org, self.admin, [msg2])], mr_mocks.calls["msg_resend"])

        # restricted and suspended orgs don't see resend as option
        self.org.restrict(Org.RESTRICTED_STAFF)

        response = self.client.get(failed_url)
        self.assertNotIn("resend", [a["key"] for a in response.context["list_bulk_actions"]])

        self.org.suspend()

        response = self.client.get(failed_url)
        self.assertNotIn("resend", [a["key"] for a in response.context["list_bulk_actions"]])

    def test_filter(self):
        flow = self.create_flow("Flow")
        joe = self.create_contact("Joe Blow", phone="+250788000001")
        frank = self.create_contact("Frank Blow", phone="+250788000002")

        # create labels
        label1 = self.create_label("label1")
        label2 = self.create_label("label2")
        label3 = self.create_label("label3")

        # create some messages
        msg1 = self.create_incoming_msg(joe, "test1")
        msg2 = self.create_incoming_msg(frank, "test2")
        msg3 = self.create_incoming_msg(frank, "test3")
        msg4 = self.create_incoming_msg(joe, "test4", archived=True)
        msg5 = self.create_incoming_msg(joe, "test5", visibility=Msg.VISIBILITY_DELETED_BY_USER)
        msg6 = self.create_incoming_msg(joe, "IVR test", flow=flow)

        # apply the labels
        label1.toggle_label([msg1, msg2], add=True)
        label2.toggle_label([msg2, msg3], add=True)
        label3.toggle_label([msg1, msg2, msg3, msg4, msg5, msg6], add=True)

        label1_url = reverse("msgs.msg_filter", args=[label1.uuid])
        label3_url = reverse("msgs.msg_filter", args=[label3.uuid])

        # can't visit a filter page as a non-org user
        response = self.requestView(label3_url, self.non_org_user)
        self.assertRedirect(response, reverse("orgs.org_choose"))

        # can as org viewer user
        response = self.requestView(label3_url, self.editor, HTTP_X_TEMBA_SPA=1)
        self.assertEqual(f"/msg/labels/{label3.uuid}", response.headers[TEMBA_MENU_SELECTION])
        self.assertEqual(200, response.status_code)
        self.assertBulkActions(response, ["label"])

        self.assertContentMenu(label3_url, self.editor, ["Edit", "Delete", "-", "Export", "Usages"])
        self.assertContentMenu(label1_url, self.admin, ["Edit", "Delete", "-", "Export", "Usages"])

        # the filter view exposes a label-scoped endpoint and a label-name subtitle
        new_response = self.client.get(label1_url)
        self.assertContains(new_response, "temba-msg-list")
        self.assertEqual(f"/api/internal/messages.json?label={label1.uuid}", new_response.context["list_url"])
        self.assertIn("label1", new_response.context["list_subtitle"])

        # labels from other workspaces or which have been deleted are a 404
        other_label = self.create_label("Other", org=self.org2)
        response = self.client.get(reverse("msgs.msg_filter", args=[other_label.uuid]))
        self.assertEqual(404, response.status_code)

        label1.soft_delete(self.admin)
        response = self.client.get(label1_url)
        self.assertEqual(404, response.status_code)

        response = self.client.get("/msg/filter/abc/")
        self.assertEqual(404, response.status_code)

    def test_export(self):
        export_url = reverse("msgs.msg_export")

        label = self.create_label("Test")
        testers = self.create_group("Testers", contacts=[])
        gender = self.create_field("gender", "Gender")

        self.assertRequestDisallowed(export_url, [None, self.operator])
        response = self.assertUpdateFetch(
            export_url + "?l=I",
            [self.editor, self.admin],
            form_fields=(
                "start_date",
                "end_date",
                "with_fields",
                "with_groups",
                "export_all",
            ),
        )
        self.assertNotContains(response, "already an export in progress")

        # create a dummy export task so that we won't be able to export
        blocking_export = MessageExport.create(
            self.org, self.admin, start_date=date.today() - timedelta(days=7), end_date=date.today()
        )

        response = self.client.get(export_url + "?l=I")
        self.assertContains(response, "already an export in progress")

        # check we can't submit in case a user opens the form and whilst another user is starting an export
        response = self.client.post(
            export_url + "?l=I", {"start_date": "2022-06-28", "end_date": "2022-09-28", "export_all": 1}
        )
        self.assertContains(response, "already an export in progress")
        self.assertEqual(1, Export.objects.count())

        # mark that one as finished so it's no longer a blocker
        blocking_export.status = Export.STATUS_COMPLETE
        blocking_export.save(update_fields=("status",))

        # try to submit with no values
        response = self.client.post(export_url + "?l=I", {})
        self.assertFormError(response.context["form"], "start_date", "This field is required.")
        self.assertFormError(response.context["form"], "end_date", "This field is required.")
        self.assertFormError(response.context["form"], "export_all", "This field is required.")

        # submit for inbox export
        response = self.client.post(
            export_url + "?l=I",
            {
                "start_date": "2022-06-28",
                "end_date": "2022-09-28",
                "with_groups": [testers.id],
                "with_fields": [gender.id],
                "export_all": 0,
            },
        )
        self.assertEqual(200, response.status_code)

        export = Export.objects.exclude(id=blocking_export.id).get()
        self.assertEqual("message", export.export_type)
        self.assertEqual(date(2022, 6, 28), export.start_date)
        self.assertEqual(date(2022, 9, 28), export.end_date)
        self.assertEqual(
            {"with_groups": [testers.id], "with_fields": [gender.id], "label_uuid": None, "system_label": "I"},
            export.config,
        )

        # submit user label export
        response = self.client.post(
            export_url + f"?l={label.uuid}",
            {
                "start_date": "2022-06-28",
                "end_date": "2022-09-28",
                "with_groups": [testers.id],
                "with_fields": [gender.id],
                "export_all": 0,
            },
        )
        self.assertEqual(200, response.status_code)

        export = Export.objects.exclude(id=blocking_export.id).last()
        self.assertEqual(
            {
                "with_groups": [testers.id],
                "with_fields": [gender.id],
                "label_uuid": str(label.uuid),
                "system_label": None,
            },
            export.config,
        )
