from django.db import connection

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
