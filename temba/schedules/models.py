import calendar
import logging
from datetime import datetime, time, timedelta, timezone as tzone

from dateutil.relativedelta import relativedelta

from django.contrib.humanize.templatetags.humanize import ordinal
from django.db import models
from django.db.models import Index, Q
from django.utils import timezone
from django.utils.timesince import timeuntil
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)


class Schedule(models.Model):
    """
    Describes a point in the future to execute some action. These are used to schedule Broadcasts
    as a single event or with a specified interval for recurrence.
    """

    REPEAT_NEVER = "O"
    REPEAT_DAILY = "D"
    REPEAT_WEEKLY = "W"
    REPEAT_MONTHLY = "M"
    REPEAT_YEARLY = "Y"
    REPEAT_CHOICES = (
        (REPEAT_NEVER, _("Never")),
        (REPEAT_DAILY, _("Daily")),
        (REPEAT_WEEKLY, _("Weekly")),
        (REPEAT_MONTHLY, _("Monthly")),
        (REPEAT_YEARLY, _("Yearly")),
    )

    REPEAT_DAYS_CHOICES = (
        ("M", _("Monday")),
        ("T", _("Tuesday")),
        ("W", _("Wednesday")),
        ("R", _("Thursday")),
        ("F", _("Friday")),
        ("S", _("Saturday")),
        ("U", _("Sunday")),
    )

    DAYS_OF_WEEK_DISPLAY = {
        "M": _("Monday"),
        "T": _("Tuesday"),
        "W": _("Wednesday"),
        "R": _("Thursday"),
        "F": _("Friday"),
        "S": _("Saturday"),
        "U": _("Sunday"),
    }

    # ordered in the same way as python's weekday function
    DAYS_OF_WEEK_OFFSET = "MTWRFSU"

    org = models.ForeignKey("orgs.Org", on_delete=models.PROTECT, related_name="schedules")
    repeat_period = models.CharField(max_length=1, choices=REPEAT_CHOICES)

    # the time of the day this schedule will fire (in org timezone)
    repeat_hour_of_day = models.IntegerField(null=True)
    repeat_minute_of_hour = models.IntegerField(null=True)

    # the day of the month this will repeat on (only for monthly repeats, 1-31)
    repeat_day_of_month = models.IntegerField(null=True)

    # what days of the week this will repeat on (only for weekly repeats) One of MTWRFSU
    repeat_days_of_week = models.CharField(null=True, max_length=7)

    is_paused = models.BooleanField(default=False)

    last_fire = models.DateTimeField(null=True)
    next_fire = models.DateTimeField()

    @classmethod
    def create(cls, org, start_time, repeat_period, repeat_days_of_week=None, now=None):
        assert not repeat_days_of_week or set(repeat_days_of_week).issubset(cls.DAYS_OF_WEEK_OFFSET)

        schedule = cls(org=org, repeat_period=repeat_period, is_paused=org.status == org.STATUS_SUSPENDED)
        schedule.update_schedule(start_time, repeat_period, repeat_days_of_week, now=now)
        return schedule

    def update_schedule(self, start_time, repeat_period: str, repeat_days_of_week: str, now=None):
        if not now:
            now = timezone.now()

        tz = self.org.timezone
        self.repeat_period = repeat_period

        if repeat_period == Schedule.REPEAT_NEVER:
            self.repeat_minute_of_hour = None
            self.repeat_hour_of_day = None
            self.repeat_day_of_month = None
            self.repeat_days_of_week = None

            self.next_fire = start_time

        else:
            # our start time needs to be in the org timezone so that we always fire at the
            # appropriate hour regardless of timezone / dst changes
            start_time = start_time.astimezone(tz)

            self.repeat_hour_of_day = start_time.hour
            self.repeat_minute_of_hour = start_time.minute
            self.repeat_days_of_week = None
            self.repeat_day_of_month = None

            if repeat_period == Schedule.REPEAT_WEEKLY:
                self.repeat_days_of_week = repeat_days_of_week

            elif repeat_period == Schedule.REPEAT_MONTHLY:
                self.repeat_day_of_month = start_time.day

            # for recurring schedules if the start time is in the past, calculate our next fire and set that
            if start_time < now:
                self.next_fire = self.calculate_next_fire(now)
            else:
                self.next_fire = start_time

        if self._state.adding:
            self.save()
        else:
            self.save(
                update_fields=(
                    "repeat_period",
                    "repeat_hour_of_day",
                    "repeat_minute_of_hour",
                    "repeat_days_of_week",
                    "repeat_day_of_month",
                    "next_fire",
                )
            )

    def project_fires(self, horizon) -> list:
        """
        Projects future fires for this schedule from `next_fire` up to and including `horizon`. A
        one-off schedule returns just `next_fire` (if before the horizon); a repeating schedule
        iterates `calculate_next_fire` to build successive occurrences while they remain inside the
        window. A safety cap guards against pathological schedules that fail to advance.
        """

        if self.next_fire is None or self.next_fire > horizon:
            return []

        fires = [self.next_fire]
        if self.repeat_period == Schedule.REPEAT_NEVER:
            return fires

        # the safety cap guards against a pathological schedule that never advances past the horizon;
        # if it's ever hit we silently return the truncated list rather than erroring (no real schedule
        # repeats often enough to produce this many fires within a one-year window)
        safety_cap = 10_000
        for _i in range(safety_cap - 1):
            next_fire = self.calculate_next_fire(fires[-1])
            if not next_fire or next_fire <= fires[-1] or next_fire > horizon:
                break
            fires.append(next_fire)
        return fires

    def calculate_next_fire(self, now):
        """
        Get the next point in the future when our schedule should fire again. Note this should only be called to find
        the next scheduled event as it will force the next date to meet the criteria in day_of_month, days_of_week etc..
        """

        tz = self.org.timezone
        hour = self.repeat_hour_of_day
        minute = self.repeat_minute_of_hour

        # start from the trigger date
        next_fire = now.astimezone(tz)
        next_fire = next_fire.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # if monthly, set to the day of the month scheduled and move forward until we are in the future
        if self.repeat_period == Schedule.REPEAT_MONTHLY:
            while True:
                weekday, days = calendar.monthrange(next_fire.year, next_fire.month)
                day_of_month = min(days, self.repeat_day_of_month)
                next_fire = next_fire.replace(day=day_of_month, hour=hour, minute=minute)
                if next_fire > now:
                    break

                next_fire = self._next_month(next_fire, tz, hour, minute)

            return next_fire

        # if weekly, move forward until we're in the future and on an appropriate day of the week
        elif self.repeat_period == Schedule.REPEAT_WEEKLY:
            assert self.repeat_days_of_week != "" and self.repeat_days_of_week is not None

            while next_fire <= now or self._day_of_week(next_fire) not in self.repeat_days_of_week:
                next_fire = self._next_day(next_fire, tz, hour, minute)

            return next_fire

        elif self.repeat_period == Schedule.REPEAT_DAILY:
            while next_fire <= now:
                next_fire = self._next_day(next_fire, tz, hour, minute)

            return next_fire
        elif self.repeat_period == Schedule.REPEAT_YEARLY:
            while next_fire <= now:
                next_fire = (
                    (next_fire.astimezone(tzone.utc) + relativedelta(years=1))
                    .astimezone(tz)
                    .replace(hour=hour, minute=minute)
                )

            return next_fire

    def get_repeat_days_display(self):
        return [Schedule.DAYS_OF_WEEK_DISPLAY[d] for d in self.repeat_days_of_week] if self.repeat_days_of_week else []

    def get_display(self):
        if self.repeat_period == self.REPEAT_NEVER:
            return _("in %(timeperiod)s") % {"timeperiod": timeuntil(self.next_fire)} if self.next_fire else ""
        elif self.repeat_period == self.REPEAT_DAILY:
            time_of_day = time(self.repeat_hour_of_day, self.repeat_minute_of_hour, 0).strftime("%H:%M")
            return _("each day at %(time)s") % {"time": time_of_day}
        elif self.repeat_period == self.REPEAT_WEEKLY:
            days = [str(day) for day in self.get_repeat_days_display()]
            return _("each week on %(daysofweek)s" % {"daysofweek": ", ".join(days)})
        elif self.repeat_period == self.REPEAT_MONTHLY:
            return _("each month on the %(dayofmonth)s" % {"dayofmonth": ordinal(self.repeat_day_of_month)})
        elif self.repeat_period == self.REPEAT_YEARLY:
            return _(
                "each year on %(month)s %(day)s"
                % {"month": self.next_fire.strftime("%B"), "day": ordinal(self.next_fire.strftime("%d"))}
            )

    @staticmethod
    def _next_day(d, tz, hour: int, minute: int):
        """
        The same time of day on the next calendar day in the given timezone. Advancing by adding 24 hours in UTC
        isn't safe: on a DST fall-back day (25 local hours) that lands on the same local day, which would make the
        loops above never advance.
        """
        return datetime.combine(d.date() + timedelta(days=1), time(hour, minute), tzinfo=tz)

    @staticmethod
    def _next_month(d, tz, hour: int, minute: int):
        """
        The first day of the next calendar month in the given timezone. Adding a month in UTC isn't safe: where the
        timezone is ahead of UTC that can land later in the same local month, which would make the loop above never
        advance, e.g. 00:16 on Dec 1 in UTC+2 is Nov 30 in UTC, and a month later is still Dec 31 locally.
        """
        year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return datetime(year, month, 1, hour, minute, tzinfo=tz)

    @staticmethod
    def _day_of_week(d):
        """
        Converts a datetime to a day of the week code (M..U)
        """
        return Schedule.DAYS_OF_WEEK_OFFSET[d.weekday()]

    @classmethod
    def pause_for_orgs(cls, org_ids):
        """
        Pauses all schedules of the given orgs, e.g. because they've been suspended
        """
        cls.objects.filter(org_id__in=org_ids, is_paused=False).update(is_paused=True)

    @classmethod
    def resume_for_orgs(cls, org_ids):
        """
        Resumes the paused schedules of the given orgs, except those of archived triggers. Repeats missed while paused
        are skipped rather than all fired at once, and one-offs whose time has passed are deleted along with their
        broadcast or trigger, as they would have been had they fired, rather than sent late.
        """
        from temba.msgs.models import Broadcast
        from temba.triggers.models import Trigger

        now = timezone.now()
        paused = cls.objects.filter(org_id__in=org_ids, is_paused=True).exclude(trigger__is_archived=True)
        missed = paused.filter(next_fire__lt=now)

        missed_once = list(missed.filter(repeat_period=cls.REPEAT_NEVER).values_list("id", flat=True))
        if missed_once:
            Broadcast.objects.filter(org_id__in=org_ids, schedule_id__in=missed_once).update(
                is_active=False, deleted_on=now, modified_on=now, schedule=None
            )
            Trigger.objects.filter(org_id__in=org_ids, schedule_id__in=missed_once).update(
                deleted_on=now, modified_on=now, schedule=None
            )
            cls.objects.filter(id__in=missed_once).delete()

        missed_repeats = list(missed.exclude(repeat_period=cls.REPEAT_NEVER).select_related("org"))
        for schedule in missed_repeats:
            schedule.next_fire = schedule.calculate_next_fire(now)
        cls.objects.bulk_update(missed_repeats, ["next_fire"])

        paused.update(is_paused=False)

    def pause(self):
        self.is_paused = True
        self.save(update_fields=("is_paused",))

    def resume(self, now=None):
        """
        Resumes this schedule, skipping any repeats missed while it was paused so they don't all fire at once
        """
        now = now or timezone.now()

        self.is_paused = False
        if self.repeat_period != Schedule.REPEAT_NEVER and self.next_fire < now:
            self.next_fire = self.calculate_next_fire(now)

        self.save(update_fields=("is_paused", "next_fire"))

    def __repr__(self):  # pragma: no cover
        return f'<Schedule: id={self.id} repeat="{self.get_display()}" next={str(self.next_fire)}>'

    class Meta:
        indexes = [
            # used by mailroom for fetching schedules that need to be fired
            Index(name="schedules_due", fields=["next_fire"], condition=Q(is_paused=False))
        ]
