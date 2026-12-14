from datetime import datetime, timedelta, timezone as tzone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from temba.msgs.models import Broadcast, Media
from temba.orgs.models import Org
from temba.tests import MigrationTest, TembaTest
from temba.triggers.models import Trigger
from temba.utils.compose import compose_deserialize_attachments

from .models import Schedule


class ScheduleTest(TembaTest):
    def setUp(self):
        super().setUp()
        self.joe = self.create_contact("Joe Blow", phone="123")

    def test_get_repeat_days_display(self):
        sched = Schedule.create(self.org, timezone.now(), Schedule.REPEAT_WEEKLY, "M")
        self.assertEqual(sched.get_repeat_days_display(), ["Monday"])

        sched = Schedule.create(self.org, timezone.now(), Schedule.REPEAT_WEEKLY, "TRFSU")
        self.assertEqual(sched.get_repeat_days_display(), ["Tuesday", "Thursday", "Friday", "Saturday", "Sunday"])

        sched = Schedule.create(self.org, timezone.now(), Schedule.REPEAT_WEEKLY, "MTWRFSU")
        self.assertEqual(
            sched.get_repeat_days_display(),
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        )

    def test_pause_for_suspended_orgs(self):
        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.save(update_fields=("features",))
        child = self.org.create_new(self.admin, "Child", tzone.utc, as_child=True)
        staff_suspended = self.org.create_new(self.admin, "Staff Suspended", tzone.utc, as_child=True)

        def create_schedule(org, repeat_period, next_fire):
            sched = Schedule.create(org, timezone.now() + timedelta(days=1), repeat_period)
            Schedule.objects.filter(id=sched.id).update(next_fire=next_fire)
            return sched

        three_days_ago = timezone.now() - timedelta(days=3)
        tomorrow = timezone.now() + timedelta(days=1)
        daily = create_schedule(self.org, Schedule.REPEAT_DAILY, three_days_ago)
        missed_once = create_schedule(self.org, Schedule.REPEAT_NEVER, three_days_ago)
        future_once = create_schedule(self.org, Schedule.REPEAT_NEVER, tomorrow)
        child_daily = create_schedule(child, Schedule.REPEAT_DAILY, three_days_ago)
        staff_daily = create_schedule(staff_suspended, Schedule.REPEAT_DAILY, three_days_ago)
        other_org = create_schedule(self.org2, Schedule.REPEAT_DAILY, three_days_ago)

        missed_bcast = self.create_broadcast(
            self.admin, {"eng": {"text": "Hi"}}, contacts=[self.joe], schedule=missed_once
        )

        flow = self.create_flow("Test")
        missed_trigger = Trigger.create(
            self.org,
            self.admin,
            Trigger.TYPE_SCHEDULE,
            flow,
            schedule=create_schedule(self.org, Schedule.REPEAT_NEVER, three_days_ago),
            contacts=[self.joe],
        )
        archived = Trigger.create(
            self.org,
            self.admin,
            Trigger.TYPE_SCHEDULE,
            flow,
            schedule=create_schedule(self.org, Schedule.REPEAT_DAILY, three_days_ago),
            groups=[self.create_group("Testers", contacts=[])],
        )
        archived.archive(self.admin)

        def assert_paused(sched, paused: bool):
            sched.refresh_from_db()
            self.assertEqual(paused, sched.is_paused, f"unexpected is_paused for schedule #{sched.id}")

        # a child suspended for its own reason isn't affected by its parent's status
        staff_suspended.suspend(Org.RESTRICTED_STAFF)
        assert_paused(staff_daily, True)

        # a billing suspension cascades to children, so pauses their schedules too
        self.org.restrict(Org.RESTRICTED_BILLING)
        self.org.suspend()

        for sched in (daily, missed_once, future_once, child_daily, missed_trigger.schedule, archived.schedule):
            assert_paused(sched, True)
        assert_paused(other_org, False)

        # a schedule created in a suspended org starts paused
        self.assertTrue(Schedule.create(self.org, timezone.now(), Schedule.REPEAT_DAILY).is_paused)

        # restoring a trigger doesn't resume its schedule while the org is suspended
        archived.restore(self.admin)
        assert_paused(archived.schedule, True)
        archived.archive(self.admin)

        # reactivating resumes them, except those of an archived trigger or a child suspended for its own reason
        self.org.reactivate()

        for sched in (daily, future_once, child_daily):
            assert_paused(sched, False)
        assert_paused(archived.schedule, True)
        assert_paused(staff_daily, True)

        # skipping missed repeats
        self.assertGreater(daily.next_fire, timezone.now())
        self.assertGreater(child_daily.next_fire, timezone.now())
        self.assertEqual(tomorrow, future_once.next_fire)

        # and deleting missed one-offs along with their broadcast or trigger
        self.assertFalse(Schedule.objects.filter(id__in=(missed_once.id, missed_trigger.schedule_id)).exists())
        missed_bcast.refresh_from_db()
        missed_trigger.refresh_from_db()
        self.assertFalse(missed_bcast.is_active)
        self.assertIsNotNone(missed_bcast.deleted_on)
        self.assertIsNone(missed_bcast.schedule)
        self.assertIsNotNone(missed_trigger.deleted_on)
        self.assertIsNone(missed_trigger.schedule)

        # restoring the trigger now resumes it too
        archived.restore(self.admin)
        assert_paused(archived.schedule, False)
        self.assertGreater(archived.schedule.next_fire, timezone.now())

        # restricting doesn't pause anything
        self.org.restrict(Org.RESTRICTED_STAFF)
        assert_paused(daily, False)

    def test_schedules(self):
        default_tz = ZoneInfo("Africa/Kigali")

        tcs = [
            dict(
                label="one time in the future (fire once)",
                trigger_date=datetime(2013, 1, 2, hour=10),
                now=datetime(2013, 1, 1, hour=9),
                repeat_period=Schedule.REPEAT_NEVER,
                first=datetime(2013, 1, 2, hour=10),
                next=[],
                display="in 0\xa0minutes",
            ),
            dict(
                label="daily repeating starting in the past",
                trigger_date=datetime(2013, 1, 2, hour=10),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_DAILY,
                first=datetime(2013, 1, 3, hour=10),
                next=[datetime(2013, 1, 4, hour=10), datetime(2013, 1, 5, hour=10)],
                display="each day at 10:00",
            ),
            dict(
                label="monthly across start of DST",
                trigger_date=datetime(2019, 2, 10, hour=10),
                now=datetime(2019, 1, 1, hour=9),
                repeat_period=Schedule.REPEAT_MONTHLY,
                tz=ZoneInfo("America/Los_Angeles"),
                first=datetime(2019, 2, 10, hour=10),
                next=[
                    datetime(2019, 3, 10, hour=10),
                    datetime(2019, 4, 10, hour=10),
                    datetime(2019, 5, 10, hour=10),
                    datetime(2019, 6, 10, hour=10),
                    datetime(2019, 7, 10, hour=10),
                    datetime(2019, 8, 10, hour=10),
                    datetime(2019, 9, 10, hour=10),
                    datetime(2019, 10, 10, hour=10),
                    datetime(2019, 11, 10, hour=10),
                ],
                display="each month on the 10th",
            ),
            dict(
                label="weekly across start of DST",
                trigger_date=datetime(2019, 3, 2, hour=10),
                now=datetime(2019, 1, 1, hour=9),
                repeat_period=Schedule.REPEAT_WEEKLY,
                repeat_days_of_week="S",
                tz=ZoneInfo("America/Los_Angeles"),
                first=datetime(2019, 3, 2, hour=10),
                next=[datetime(2019, 3, 9, hour=10), datetime(2019, 3, 16, hour=10)],
                display="each week on Saturday",
            ),
            dict(
                label="weekly across end of DST",
                trigger_date=datetime(2019, 11, 2, hour=10),
                now=datetime(2019, 11, 1, hour=9),
                repeat_period=Schedule.REPEAT_WEEKLY,
                repeat_days_of_week="S",
                tz=ZoneInfo("America/Los_Angeles"),
                first=datetime(2019, 11, 2, hour=10),
                next=[datetime(2019, 11, 9, hour=10), datetime(2019, 11, 16, hour=10)],
                display="each week on Saturday",
            ),
            dict(
                label="daily across start of DST",
                trigger_date=datetime(2019, 3, 8, hour=10),
                now=datetime(2019, 1, 1, hour=9),
                repeat_period=Schedule.REPEAT_DAILY,
                tz=ZoneInfo("America/Los_Angeles"),
                first=datetime(2019, 3, 8, hour=10),
                next=[datetime(2019, 3, 9, hour=10), datetime(2019, 3, 10, hour=10), datetime(2019, 3, 11, hour=10)],
                display="each day at 10:00",
            ),
            dict(
                label="daily across end of DST",
                trigger_date=datetime(2019, 11, 2, hour=10),
                now=datetime(2019, 1, 1, hour=9),
                repeat_period=Schedule.REPEAT_DAILY,
                tz=ZoneInfo("America/Los_Angeles"),
                first=datetime(2019, 11, 2, hour=10),
                next=[datetime(2019, 11, 3, hour=10), datetime(2019, 11, 4, hour=10), datetime(2019, 11, 5, hour=10)],
                display="each day at 10:00",
            ),
            dict(
                label="daily at midnight across end of DST",  # a 25-hour day, which used to loop forever
                trigger_date=datetime(2026, 10, 24, hour=0),
                now=datetime(2026, 10, 23, hour=9),
                repeat_period=Schedule.REPEAT_DAILY,
                tz=ZoneInfo("Europe/London"),
                first=datetime(2026, 10, 24, hour=0),
                next=[datetime(2026, 10, 25, hour=0), datetime(2026, 10, 26, hour=0), datetime(2026, 10, 27, hour=0)],
                display="each day at 00:00",
            ),
            dict(
                label="weekly at midnight across end of DST",
                trigger_date=datetime(2026, 10, 18, hour=0),
                now=datetime(2026, 10, 17, hour=9),
                repeat_period=Schedule.REPEAT_WEEKLY,
                repeat_days_of_week="U",
                tz=ZoneInfo("Europe/London"),
                first=datetime(2026, 10, 18, hour=0),
                next=[datetime(2026, 10, 25, hour=0), datetime(2026, 11, 1, hour=0)],
                display="each week on Sunday",
            ),
            dict(
                label="weekly repeating starting on non weekly day of the week",
                trigger_date=datetime(2013, 1, 2, hour=10),
                now=datetime(2013, 1, 2, hour=9),
                repeat_period=Schedule.REPEAT_WEEKLY,
                repeat_days_of_week="RS",
                first=datetime(2013, 1, 2, hour=10),
                next=[
                    datetime(2013, 1, 3, hour=10),
                    datetime(2013, 1, 5, hour=10),
                    datetime(2013, 1, 10, hour=10),
                    datetime(2013, 1, 12, hour=10),
                ],
                display="each week on Thursday, Saturday",
            ),
            dict(
                label="weekly repeat starting in the past",
                trigger_date=datetime(2013, 1, 2, hour=10),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_WEEKLY,
                repeat_days_of_week="RS",
                first=datetime(2013, 1, 3, hour=10),
                next=[datetime(2013, 1, 5, hour=10), datetime(2013, 1, 10, hour=10), datetime(2013, 1, 12, hour=10)],
                display="each week on Thursday, Saturday",
            ),
            dict(
                label="monthly repeat starting in the past",
                trigger_date=datetime(2013, 1, 2, hour=10, minute=35),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_MONTHLY,
                first=datetime(2013, 2, 2, hour=10, minute=35),
                next=[
                    datetime(2013, 3, 2, hour=10, minute=35),
                    datetime(2013, 4, 2, hour=10, minute=35),
                    datetime(2013, 5, 2, hour=10, minute=35),
                ],
                display="each month on the 2nd",
            ),
            dict(
                label="monthly on 31st",
                trigger_date=datetime(2013, 1, 31, hour=10, minute=35),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_MONTHLY,
                first=datetime(2013, 1, 31, hour=10, minute=35),
                next=[
                    datetime(2013, 2, 28, hour=10, minute=35),
                    datetime(2013, 3, 31, hour=10, minute=35),
                    datetime(2013, 4, 30, hour=10, minute=35),
                ],
                display="each month on the 31st",
            ),
            dict(
                label="monthly on 1st just after midnight ahead of UTC",  # used to loop forever
                trigger_date=datetime(2026, 12, 1, hour=0, minute=16),
                now=datetime(2026, 12, 1, hour=0, minute=17),
                repeat_period=Schedule.REPEAT_MONTHLY,
                tz=ZoneInfo("Africa/Kigali"),
                first=datetime(2027, 1, 1, hour=0, minute=16),
                next=[datetime(2027, 2, 1, hour=0, minute=16), datetime(2027, 3, 1, hour=0, minute=16)],
                display="each month on the 1st",
            ),
            dict(
                label="yearly repeating starting in the future",
                trigger_date=datetime(2013, 1, 3, hour=10),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_YEARLY,
                first=datetime(2013, 1, 3, hour=10),
                next=[datetime(2014, 1, 3, hour=10), datetime(2015, 1, 3, hour=10)],
                display="each year on January 3rd",
            ),
            dict(
                label="yearly repeating starting in the past",
                trigger_date=datetime(2013, 1, 3, hour=8),
                now=datetime(2013, 1, 3, hour=9),
                repeat_period=Schedule.REPEAT_YEARLY,
                first=datetime(2014, 1, 3, hour=8),
                next=[datetime(2015, 1, 3, hour=8), datetime(2016, 1, 3, hour=8)],
                display="each year on January 3rd",
            ),
        ]

        for tc in tcs:
            tz = tc.get("tz", default_tz)
            self.org.timezone = tz

            label = tc["label"]
            trigger_date = tc["trigger_date"].replace(tzinfo=tz)
            now = tc["now"].replace(tzinfo=tz)

            sched = Schedule.create(
                self.org, trigger_date, tc["repeat_period"], repeat_days_of_week=tc.get("repeat_days_of_week"), now=now
            )

            first = tc.get("first")
            first = first.replace(tzinfo=tz) if first else None

            self.assertEqual(tc["repeat_period"], sched.repeat_period, label)
            self.assertEqual(tc.get("repeat_days_of_week"), sched.repeat_days_of_week, label)

            if tc["repeat_period"] != Schedule.REPEAT_NEVER:
                self.assertEqual(trigger_date.hour, sched.repeat_hour_of_day, label)
                self.assertEqual(trigger_date.minute, sched.repeat_minute_of_hour, label)
            else:
                self.assertIsNone(sched.repeat_hour_of_day, label)
                self.assertIsNone(sched.repeat_minute_of_hour, label)

            self.assertEqual(first, sched.next_fire, label)

            next_fire = sched.next_fire
            for next in tc["next"]:
                next_fire = sched.calculate_next_fire(next_fire)
                expected_next = next.replace(tzinfo=tz) if next else None
                self.assertEqual(expected_next, next_fire, f"{label}: {expected_next} != {next_fire}")

            self.assertEqual(tc["display"], sched.get_display(), f"display mismatch for {label}")

    def test_update_near_day_boundary(self):
        self.org.timezone = ZoneInfo("US/Eastern")
        self.org.save(update_fields=("timezone",))
        tz = self.org.timezone

        text = "A broadcast to Joe"
        media_attachments = []
        media = Media.from_upload(
            self.org,
            self.admin,
            self.upload(f"{settings.TESTDATA_DIR}/media/steve marten.jpg", "image/jpeg"),
            process=False,
        )
        media_attachments.append({"content_type": media.content_type, "url": media.url})
        compose_deserialize_attachments(media_attachments)

        sched = Schedule.create(self.org, timezone.now(), Schedule.REPEAT_DAILY)

        # our view asserts that our schedule is connected to a broadcast
        self.create_broadcast(
            self.admin,
            {"eng": {"text": text}},
            contacts=[self.joe],
            status=Broadcast.STATUS_PENDING,
            schedule=sched,
        )

        # way off into the future, but at 11pm NYT
        start_date = datetime(2050, 1, 3, 23, 0, 0, 0)
        start_date = start_date.replace(tzinfo=tz)
        start_date = start_date.astimezone(tzone.utc)

        sched.update_schedule(start_date, Schedule.REPEAT_DAILY, "")
        sched.refresh_from_db()

        # 11pm in NY should be 4am UTC the next day
        self.assertEqual("2050-01-04 04:00:00+00:00", str(sched.next_fire))

        start_date = datetime(2050, 1, 3, 23, 45, 0, 0)
        start_date = start_date.replace(tzinfo=tz)
        start_date = start_date.astimezone(tzone.utc)

        sched.update_schedule(start_date, Schedule.REPEAT_DAILY, "")
        sched.refresh_from_db()

        # next fire should fall at the right hour and minute
        self.assertIn("04:45:00+00:00", str(sched.next_fire))


class PauseSuspendedTest(MigrationTest):
    app = "schedules"
    migrate_from = "0031_alter_schedule_id"
    migrate_to = "0032_pause_suspended"

    def setUpBeforeMigration(self, apps):
        Org.objects.filter(id=self.org2.id).update(status=Org.STATUS_SUSPENDED, status_changed_on=timezone.now())

        self.active = Schedule.create(self.org, timezone.now(), Schedule.REPEAT_DAILY)
        self.suspended = Schedule.create(self.org2, timezone.now(), Schedule.REPEAT_DAILY)
        Schedule.objects.filter(id=self.suspended.id).update(is_paused=False)

    def test_migration(self):
        self.active.refresh_from_db()
        self.suspended.refresh_from_db()

        self.assertFalse(self.active.is_paused)
        self.assertTrue(self.suspended.is_paused)
