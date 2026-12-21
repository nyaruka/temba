from datetime import datetime, timedelta, timezone as tzone
from unittest.mock import patch

from django.db import IntegrityError, ProgrammingError, transaction
from django.utils import timezone

from temba.flows.models import FlowSession
from temba.flows.tasks import trim_flow_sessions
from temba.tests import TembaTest
from temba.utils.uuid import uuid4


class FlowSessionTest(TembaTest):
    def test_ended_on_constraint(self):
        contact = self.create_contact("Ben Haggerty", phone="+250788123123")

        # sessions which haven't ended, i.e. waiting or suspended at a service request, don't need an ended_on
        for status in (FlowSession.STATUS_ACTIVE, FlowSession.STATUS_SUSPENDED, FlowSession.STATUS_WAITING):
            FlowSession.objects.create(uuid=uuid4(), contact_uuid=contact.uuid, output={}, status=status)

        # but ended ones do
        with self.assertRaises(IntegrityError):
            FlowSession.objects.create(
                uuid=uuid4(), contact_uuid=contact.uuid, output={}, status=FlowSession.STATUS_COMPLETED
            )

    def test_status_change_trigger(self):
        contact = self.create_contact("Ben Haggerty", phone="+250788123123")

        def create(status):
            unended = (FlowSession.STATUS_ACTIVE, FlowSession.STATUS_SUSPENDED, FlowSession.STATUS_WAITING)
            ended_on = None if status in unended else timezone.now()
            return FlowSession.objects.create(
                uuid=uuid4(), contact_uuid=contact.uuid, output={}, status=status, ended_on=ended_on
            )

        def change(session, status):
            FlowSession.objects.filter(id=session.id).update(status=status)

        # a session which hasn't ended can be suspended at a service request, go on to wait, and be suspended again
        session = create(FlowSession.STATUS_SUSPENDED)
        change(session, FlowSession.STATUS_WAITING)
        change(session, FlowSession.STATUS_SUSPENDED)
        change(session, FlowSession.STATUS_WAITING)

        # as can one suspended as active, before suspended had a status of its own
        session = create(FlowSession.STATUS_ACTIVE)
        change(session, FlowSession.STATUS_WAITING)
        change(session, FlowSession.STATUS_SUSPENDED)

        # but an ended session can't be restarted as any of them
        session = create(FlowSession.STATUS_COMPLETED)
        for status in (FlowSession.STATUS_ACTIVE, FlowSession.STATUS_SUSPENDED, FlowSession.STATUS_WAITING):
            with self.assertRaisesRegex(ProgrammingError, "Cannot restart an exited flow session"):
                with transaction.atomic():
                    change(session, status)

    @patch("temba.flows.tasks.TRIM_SESSIONS_BATCH_SIZE", 2)
    def test_trim(self):
        contact = self.create_contact("Ben Haggerty", phone="+250788123123")

        session1 = FlowSession.objects.create(
            uuid=uuid4(),
            contact_uuid=contact.uuid,
            output={"status": "completed"},
            status=FlowSession.STATUS_COMPLETED,
            ended_on=datetime(2025, 1, 15, 0, 0, 0, 0, tzone.utc),
        )
        session2 = FlowSession.objects.create(
            uuid=uuid4(),
            contact_uuid=contact.uuid,
            output={"status": "completed"},
            status=FlowSession.STATUS_COMPLETED,
            ended_on=datetime(2025, 1, 16, 0, 0, 0, 0, tzone.utc),
        )
        session3 = FlowSession.objects.create(
            uuid=uuid4(),
            contact_uuid=contact.uuid,
            output={"status": "waiting"},
            status=FlowSession.STATUS_WAITING,
        )
        session4 = FlowSession.objects.create(
            uuid=uuid4(),
            contact_uuid=contact.uuid,
            output={"status": "completed"},
            status=FlowSession.STATUS_COMPLETED,
            ended_on=timezone.now() - timedelta(days=3),
        )

        # sessions sharing an ended_on that straddle batch boundaries
        others = [
            FlowSession.objects.create(
                uuid=uuid4(),
                contact_uuid=contact.uuid,
                output={"status": "completed"},
                status=FlowSession.STATUS_COMPLETED,
                ended_on=datetime(2025, 2, 1, 0, 0, 0, 0, tzone.utc) + timedelta(days=i // 3),
            )
            for i in range(7)
        ]

        self.assertEqual({"deleted": 9}, trim_flow_sessions())

        self.assertFalse(FlowSession.objects.filter(id=session1.id).exists())
        self.assertFalse(FlowSession.objects.filter(id=session2.id).exists())
        self.assertTrue(FlowSession.objects.filter(id=session3.id).exists())  # not ended
        self.assertTrue(FlowSession.objects.filter(id=session4.id).exists())  # ended too recently
        self.assertFalse(FlowSession.objects.filter(id__in=[s.id for s in others]).exists())
