from unittest.mock import call

from django.urls import reverse

from temba.msgs.models import Msg
from temba.tests import mock_mailroom

from . import APITest


class MessageActionsEndpointTest(APITest):
    @mock_mailroom
    def test_endpoint(self, mr_mocks):
        endpoint_url = reverse("api.v2.message_actions") + ".json"

        self.assertGetNotAllowed(endpoint_url)
        self.assertPostNotPermitted(endpoint_url, [None, self.agent])
        self.assertDeleteNotAllowed(endpoint_url)

        # create some messages to act on
        joe = self.create_contact("Joe Blow", phone="+250788123123")
        msg1 = self.create_incoming_msg(joe, "Msg #1")
        msg2 = self.create_incoming_msg(joe, "Msg #2")
        msg3 = self.create_incoming_msg(joe, "Msg #3")
        label = self.create_label("Test")

        # add label by name to messages 1 and 2
        self.assertPost(
            endpoint_url,
            self.editor,
            {"messages": [str(msg1.uuid), str(msg2.uuid)], "action": "label", "label": "Test"},
            status=204,
        )
        self.assertEqual(set(label.get_messages()), {msg1, msg2})

        # add label by its UUID to message 3
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg3.uuid)], "action": "label", "label": str(label.uuid)},
            status=204,
        )
        self.assertEqual(set(label.get_messages()), {msg1, msg2, msg3})

        # try to label with an invalid UUID
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid)], "action": "label", "label": "nope"},
            errors={"label": "No such object: nope"},
        )

        # remove label from message 2 by name (which is case-insensitive)
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg2.uuid)], "action": "unlabel", "label": "test"},
            status=204,
        )
        self.assertEqual(set(label.get_messages()), {msg1, msg3})

        # and remove from messages 1 and 3 by UUID
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid), str(msg3.uuid)], "action": "unlabel", "label": str(label.uuid)},
            status=204,
        )
        self.assertEqual(set(label.get_messages()), set())

        # try to label without specifying a label
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid), str(msg2.uuid)], "action": "label"},
            errors={"non_field_errors": 'For action "label" you should also specify a label'},
        )
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid), str(msg2.uuid)], "action": "label", "label": ""},
            errors={"label": "This field may not be null."},
        )

        # archive all messages
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid), str(msg2.uuid), str(msg3.uuid)], "action": "archive"},
            status=204,
        )
        self.assertEqual(set(Msg.objects.filter(folder=Msg.FOLDER_ARCHIVED)), {msg1, msg2, msg3})

        # restore message 1
        self.assertPost(endpoint_url, self.admin, {"messages": [str(msg1.uuid)], "action": "restore"}, status=204)
        self.assertEqual(set(Msg.objects.filter(folder=Msg.FOLDER_INBOX)), {msg1})
        self.assertEqual(set(Msg.objects.filter(folder=Msg.FOLDER_ARCHIVED)), {msg2, msg3})

        # delete messages 2
        self.assertPost(endpoint_url, self.admin, {"messages": [str(msg2.uuid)], "action": "delete"}, status=204)
        self.assertEqual([call(self.org, self.admin, [msg2])], mr_mocks.calls["msg_delete"])

        # try to act on a valid message and the message just deleted
        response = self.assertPost(
            endpoint_url, self.admin, {"messages": [str(msg2.uuid), str(msg3.uuid)], "action": "restore"}, status=200
        )

        # should get a partial success
        self.assertEqual(response.json(), {"failures": [str(msg2.uuid)]})
        self.assertEqual(set(Msg.objects.filter(folder=Msg.FOLDER_INBOX)), {msg1, msg3})

        # messages that never existed or belong to another workspace also fail
        self.create_channel("A", "Org2Channel", "123456", country="RW", org=self.org2)
        other_msg = self.create_incoming_msg(self.create_contact("Ann", phone="+250788000001", org=self.org2), "Hi")
        response = self.assertPost(
            endpoint_url,
            self.admin,
            {
                "messages": [str(msg3.uuid), "0199bd3a-6f1e-7a2b-8c3d-4e5f6a7b8c02", str(other_msg.uuid)],
                "action": "archive",
            },
            status=200,
        )
        self.assertEqual(response.json(), {"failures": ["0199bd3a-6f1e-7a2b-8c3d-4e5f6a7b8c02", str(other_msg.uuid)]})
        self.assertEqual(Msg.objects.get(id=msg3.id).folder, Msg.FOLDER_ARCHIVED)
        self.assertEqual(Msg.objects.get(id=other_msg.id).folder, Msg.FOLDER_INBOX)
        self.assertDeprecatedRecorded("message_actions#messages:id", 0)

        # ids are still accepted but are deprecated, and failures are reported as the ids that were requested
        response = self.assertPost(
            endpoint_url, self.admin, {"messages": [msg2.id, msg3.id], "action": "restore"}, status=200
        )
        self.assertEqual(response.json(), {"failures": [msg2.id]})
        self.assertEqual(Msg.objects.get(id=msg3.id).folder, Msg.FOLDER_INBOX)
        self.assertDeprecatedRecorded("message_actions#messages:id", 1)

        # and can be mixed with UUIDs, each failure being reported as it was requested
        response = self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [msg1.id, str(msg2.uuid), msg2.id, str(msg3.uuid)], "action": "archive"},
            status=200,
        )
        self.assertEqual(response.json(), {"failures": [str(msg2.uuid), msg2.id]})
        self.assertEqual(set(Msg.objects.filter(folder=Msg.FOLDER_ARCHIVED)), {msg1, msg3})
        self.assertDeprecatedRecorded("message_actions#messages:id", 2)

        # restore them for the checks that follow
        self.assertPost(
            endpoint_url, self.admin, {"messages": [str(msg1.uuid), str(msg3.uuid)], "action": "restore"}, status=204
        )

        # a string that isn't a UUID matches nothing
        response = self.assertPost(
            endpoint_url, self.admin, {"messages": [str(msg1.id), "xyz"], "action": "archive"}, status=200
        )
        self.assertEqual(response.json(), {"failures": [str(msg1.id), "xyz"]})

        # try to act on an outgoing message
        msg4 = self.create_outgoing_msg(joe, "Hi Joe")
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid), str(msg4.uuid)], "action": "archive"},
            errors={"messages": f"Not an incoming message: {msg4.uuid}"},
        )
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [msg4.id], "action": "archive"},
            errors={"messages": f"Not an incoming message: {msg4.id}"},
        )

        # form-encoded bodies are checked and reported the same way
        self.login(self.admin)
        response = self.client.post(
            endpoint_url,
            {"messages": [str(msg1.uuid), str(msg4.uuid)], "action": "archive"},
            HTTP_X_FORWARDED_HTTPS="https",
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual({"messages": [f"Not an incoming message: {msg4.uuid}"]}, response.json())
        self.assertEqual(Msg.objects.get(id=msg1.id).folder, Msg.FOLDER_INBOX)

        response = self.client.post(
            endpoint_url,
            {"messages": [str(msg1.uuid), str(msg2.uuid)], "action": "archive"},
            HTTP_X_FORWARDED_HTTPS="https",
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual({"failures": [str(msg2.uuid)]}, response.json())
        self.assertEqual(Msg.objects.get(id=msg1.id).folder, Msg.FOLDER_ARCHIVED)

        # messages must be strings or integers
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [{"uuid": str(msg1.uuid)}], "action": "archive"},
            errors={"messages": "Must be a string or integer"},
        )

        # try to provide a label for a non-labelling action
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid)], "action": "archive", "label": "Test"},
            errors={"non_field_errors": 'For action "archive" you should not specify a label'},
        )

        # try to invoke an invalid action
        self.assertPost(
            endpoint_url,
            self.admin,
            {"messages": [str(msg1.uuid)], "action": "like"},
            errors={"action": '"like" is not a valid choice.'},
        )
