from django.db import connection

from temba.channels.models import ChannelLog
from temba.msgs.models import Msg, MsgSegment
from temba.tests import TembaTest


class MsgSegmentTest(TembaTest):
    def test_check(self):
        self.assertEqual([], MsgSegment.check())

    def test_model(self):
        contact = self.create_contact("Ann", phone="+250788000001")
        msg = self.create_outgoing_msg(contact, "Hi")

        MsgSegment.objects.create(channel=self.channel, external_identifier="ext1", msg=msg, status=Msg.STATUS_WIRED)
        MsgSegment.objects.create(channel=self.channel, external_identifier="ext2", msg=msg, status=Msg.STATUS_SENT)

        seg1 = MsgSegment.objects.get(pk=(self.channel.id, "ext1"))
        self.assertEqual(msg, seg1.msg)
        self.assertEqual(Msg.STATUS_WIRED, seg1.status)
        self.assertEqual({"ext1", "ext2"}, {s.external_identifier for s in msg.segments.all()})

    def test_msg_status(self):
        contact = self.create_contact("Ann", phone="+250788000001")
        msg = self.create_outgoing_msg(contact, "Hi", status=Msg.STATUS_WIRED)

        def add_segment(ext_id, status):
            MsgSegment.objects.create(channel=self.channel, external_identifier=ext_id, msg=msg, status=status)

        # a wired message with no segments has its own status
        self.assertEqual(Msg.STATUS_WIRED, msg.get_status())

        # otherwise it has that of its least advanced part
        add_segment("ext1", Msg.STATUS_READ)
        self.assertEqual(Msg.STATUS_READ, msg.get_status())
        add_segment("ext2", Msg.STATUS_SENT)
        add_segment("ext3", Msg.STATUS_DELIVERED)
        self.assertEqual(Msg.STATUS_SENT, msg.get_status())
        add_segment("ext4", Msg.STATUS_WIRED)
        self.assertEqual(Msg.STATUS_WIRED, msg.get_status())

        # unless any part failed
        add_segment("ext5", Msg.STATUS_FAILED)
        self.assertEqual(Msg.STATUS_FAILED, msg.get_status())

        # a message which isn't wired, e.g. errored and waiting to be sent again, has its own status
        for status in (Msg.STATUS_QUEUED, Msg.STATUS_ERRORED, Msg.STATUS_FAILED, Msg.STATUS_DELIVERED):
            msg.status = status
            self.assertEqual(status, msg.get_status())

    def test_msg_logs(self):
        contact = self.create_contact("Ann", phone="+250788000001")
        send_log = self.create_channel_log(self.channel, ChannelLog.LOG_TYPE_MSG_SEND)
        status_log1 = self.create_channel_log(self.channel, ChannelLog.LOG_TYPE_MSG_STATUS)
        status_log2 = self.create_channel_log(self.channel, ChannelLog.LOG_TYPE_MSG_STATUS)
        status_log3 = self.create_channel_log(self.channel, ChannelLog.LOG_TYPE_MSG_STATUS)
        other_log = self.create_channel_log(self.channel, ChannelLog.LOG_TYPE_MSG_STATUS)

        msg = self.create_outgoing_msg(contact, "Hi", logs=[send_log])
        other_msg = self.create_outgoing_msg(contact, "Bye")

        # a message with no segments only has its own logs
        self.assertEqual([send_log.uuid], [l.uuid for l in msg.get_logs()])

        MsgSegment.objects.create(
            channel=self.channel,
            external_identifier="ext1",
            msg=msg,
            status=Msg.STATUS_DELIVERED,
            log_uuids=[status_log1.uuid, status_log2.uuid],
        )
        MsgSegment.objects.create(
            channel=self.channel,
            external_identifier="ext2",
            msg=msg,
            status=Msg.STATUS_DELIVERED,
            log_uuids=[status_log3.uuid, status_log1.uuid],  # duplicates are only fetched once
        )
        MsgSegment.objects.create(
            channel=self.channel, external_identifier="ext3", msg=msg, status=Msg.STATUS_WIRED, log_uuids=None
        )
        MsgSegment.objects.create(
            channel=self.channel,
            external_identifier="ext4",
            msg=other_msg,
            status=Msg.STATUS_DELIVERED,
            log_uuids=[other_log.uuid],
        )

        self.assertEqual(
            [send_log.uuid, status_log1.uuid, status_log2.uuid, status_log3.uuid], [l.uuid for l in msg.get_logs()]
        )

    def test_deleted_with_msg(self):
        contact = self.create_contact("Ann", phone="+250788000001")
        msg1 = self.create_outgoing_msg(contact, "Hi")
        msg2 = self.create_outgoing_msg(contact, "Bye")
        msg3 = self.create_outgoing_msg(contact, "Again")
        MsgSegment.objects.create(channel=self.channel, external_identifier="ext1", msg=msg1, status=Msg.STATUS_SENT)
        MsgSegment.objects.create(channel=self.channel, external_identifier="ext2", msg=msg2, status=Msg.STATUS_SENT)
        MsgSegment.objects.create(channel=self.channel, external_identifier="ext3", msg=msg3, status=Msg.STATUS_SENT)

        Msg.bulk_delete([msg1])

        # the cascade is in the database so also applies to messages deleted outside of Django
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM msgs_msg WHERE id = %s", [msg2.id])

        self.assertEqual({"ext3"}, set(MsgSegment.objects.values_list("external_identifier", flat=True)))
