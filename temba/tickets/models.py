import itertools
import logging
from abc import ABCMeta, abstractmethod
from collections import defaultdict
from datetime import date
from typing import Any

import openpyxl

from django.conf import settings
from django.db import models, transaction
from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Cast, Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba import mailroom
from temba.contacts.models import Contact
from temba.orgs.models import DependencyMixin, Export, ExportType, Org, OrgMembership, OrgTally
from temba.users.models import User
from temba.utils.dates import date_range
from temba.utils.db.functions import SplitPart
from temba.utils.export import MultiSheetExporter
from temba.utils.models import DeletedOnMixin, OrgAsset
from temba.utils.uuid import is_uuid

logger = logging.getLogger(__name__)


class Shortcut(OrgAsset, DeletedOnMixin):
    """
    A canned response available from the ticketing interface.
    """

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="shortcuts")
    text = models.TextField(max_length=10_000)

    @classmethod
    def create(cls, org, user, name: str, text: str):
        assert cls.is_valid_name(name), f"'{name}' is not a valid shortcut name"
        assert not org.shortcuts.filter(name__iexact=name).exists(), f"shortcut with name '{name}' already exists"

        # the flag has to commit with the change, as it's all that records it if mailroom's request is lost
        with transaction.atomic():
            shortcut = org.shortcuts.create(name=name, text=text, created_by=user, modified_by=user)
            shortcut.mark_knowledge_pending()
        return shortcut

    def mark_knowledge_pending(self):
        """
        Flags the org's shortcuts knowledge, which is derived from its shortcuts, as needing reindexing.
        """
        from temba.knowledge.models import KnowledgeSource

        source = KnowledgeSource.get_system(self.org, KnowledgeSource.TYPE_SHORTCUTS)
        if source:
            source.mark_pending()

    def soft_delete(self, user):
        self.deleted_on = timezone.now()
        self.name = self._deleted_name()
        self.modified_by = user

        with transaction.atomic():
            self.save(update_fields=("name", "deleted_on", "modified_by", "modified_on"))
            self.mark_knowledge_pending()

    class Meta:
        constraints = [models.UniqueConstraint("org", Lower("name"), name="unique_shortcut_names")]
        indexes = [
            # mailroom's staleness + delta sweep for the shortcuts knowledge source
            models.Index(name="shortcut_by_modified", fields=("org", "modified_on")),
        ]


class Topic(DeletedOnMixin, OrgAsset, DependencyMixin):
    """
    The topic of a ticket which controls who can access that ticket.
    """

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="topics")
    is_default = models.BooleanField(default=False)

    org_limit_key = Org.LIMIT_TOPICS

    @classmethod
    def create_system(cls, org):
        assert not org.topics.filter(is_default=True).exists(), "org already has default topic"

        org.topics.create(
            name="General",
            is_default=True,
            is_system=True,
            created_by=org.created_by,
            modified_by=org.modified_by,
        )

    @classmethod
    def create(cls, org, user, name: str):
        assert cls.is_valid_name(name), f"'{name}' is not a valid topic name"
        assert not org.topics.filter(name__iexact=name).exists(), f"topic with name '{name}' already exists"

        return org.topics.create(name=name, created_by=user, modified_by=user)

    @classmethod
    def create_from_import_def(cls, org, user, definition: dict):
        return cls.create(org, user, definition["name"])

    @classmethod
    def get_restriction(cls, org, user):
        """
        Returns the topics the given user is restricted to in the org, or None if they can access all of the org's
        topics. Staff, members of the org's admin groups and members whose team grants all topics are unrestricted; a
        member on a topic-limited team is restricted to that team's topics; any other user with no membership in the
        org can access nothing. This is the single source of truth for team topic access, shared by everything that
        scopes topics or tickets to a user.
        """
        if user.is_staff:
            return None

        membership = org.get_membership(user)
        if not membership:
            return cls.objects.none()

        if membership.team and not membership.team.all_topics:
            return membership.team.topics.all()

        return None

    @classmethod
    def get_accessible(cls, org, user):
        """
        Gets the topics accessible to the given user in the given org.
        """
        restricted = cls.get_restriction(org, user)
        return org.topics.filter(deleted_on=None) if restricted is None else restricted

    def soft_delete(self, user):
        assert not (self.is_system and not self.org.deleted_on), "can't delete system topics"
        assert not self.tickets.exists(), "can't delete topic with tickets"

        super().soft_delete(user)

        for team in self.teams.all():
            team.topics.remove(self)

        # delete ticket counts for this topic
        self.org.counts.prefix(
            [f"tickets:{Ticket.STATUS_OPEN}:{self.id}:", f"tickets:{Ticket.STATUS_CLOSED}:{self.id}:"]
        ).delete()

        self.deleted_on = timezone.now()
        self.name = self._deleted_name()
        self.modified_by = user
        self.save(update_fields=("name", "deleted_on", "modified_by", "modified_on"))

    def as_engine_ref(self) -> dict:
        return {"uuid": str(self.uuid), "name": self.name}

    class Meta:
        constraints = [models.UniqueConstraint("org", Lower("name"), name="unique_topic_names")]


class Team(DeletedOnMixin, OrgAsset):
    """
    Operator users are assigned to a team which controls which topics they can access.
    """

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="teams")
    topics = models.ManyToManyField(Topic, related_name="teams")
    all_topics = models.BooleanField(default=False)
    is_default = models.BooleanField(default=False)

    org_limit_key = Org.LIMIT_TEAMS
    max_topics = 10

    @classmethod
    def create_system(cls, org):
        assert not org.teams.filter(is_default=True).exists(), "org already has default team"

        org.teams.create(
            name="All Topics",
            is_default=True,
            is_system=True,
            all_topics=True,
            created_by=org.created_by,
            modified_by=org.modified_by,
        )

    @classmethod
    def create(cls, org, user, name: str, *, topics=(), all_topics: bool = False):
        assert cls.is_valid_name(name), f"'{name}' is not a valid team name"
        assert not org.teams.filter(name__iexact=name, deleted_on=None).exists()
        assert not (topics and all_topics), "can't specify topics and all_topics"

        team = org.teams.create(name=name, all_topics=all_topics, created_by=user, modified_by=user)
        team.topics.add(*topics)
        return team

    def get_users(self):
        return self.org.users.filter(orgmembership__team=self)

    def soft_delete(self, user):
        assert not (self.is_system and not self.org.deleted_on), "can't delete system teams"

        # re-assign operators in this team to the default team
        OrgMembership.objects.filter(org=self.org, team=self).update(team=self.org.default_team)

        self.name = self._deleted_name()
        self.deleted_on = timezone.now()
        self.modified_by = user
        self.save(update_fields=("name", "deleted_on", "modified_by", "modified_on"))

    class Meta:
        constraints = [models.UniqueConstraint("org", Lower("name"), name="unique_team_names")]


class Ticket(models.Model):
    """
    A ticket represents a period of human interaction with a contact.
    """

    STATUS_PENDING = "P"
    STATUS_OPEN = "O"
    STATUS_CLOSED = "C"
    STATUS_CHOICES = ((STATUS_PENDING, _("Pending")), (STATUS_OPEN, _("Open")), (STATUS_CLOSED, _("Closed")))

    OUTCOME_RESOLVED = "R"
    OUTCOME_IDLE = "I"
    OUTCOME_CHOICES = ((OUTCOME_RESOLVED, _("Resolved")), (OUTCOME_IDLE, _("Idle")))

    MAX_NOTE_LENGTH = 10_000

    uuid = models.UUIDField(unique=True)
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="tickets", db_index=False)  # indexed below
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="tickets", db_index=False)
    topic = models.ForeignKey(Topic, on_delete=models.PROTECT, related_name="tickets")

    # the status of this ticket and who it's currently assigned to
    status = models.CharField(max_length=1, choices=STATUS_CHOICES)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="assigned_tickets"
    )

    opened_on = models.DateTimeField(default=timezone.now)
    opened_in = models.ForeignKey("flows.Flow", null=True, on_delete=models.PROTECT, related_name="opened_tickets")
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="opened_tickets"
    )

    # when this ticket was first replied to, closed, modified
    replied_on = models.DateTimeField(null=True)
    closed_on = models.DateTimeField(null=True)
    modified_on = models.DateTimeField(default=timezone.now)

    # how this ticket was closed - unset on tickets closed before this was recorded
    outcome = models.CharField(max_length=1, choices=OUTCOME_CHOICES, null=True)

    # when this ticket last had activity which includes messages being sent and received, and is used for ordering
    last_activity_on = models.DateTimeField(default=timezone.now)

    def add_note(self, user: User, *, note: str):
        self.bulk_add_note(self.org, user, [self], note=note)

    @classmethod
    def bulk_assign(cls, org, user: User, tickets: list, assignee: User, *, via_api=False) -> list[str]:
        return cls._bulk_response(
            mailroom.get_client().ticket_change_assignee(org, user, tickets, assignee, via="api" if via_api else "ui")
        )

    @classmethod
    def bulk_add_note(cls, org, user: User, tickets: list, note: str, *, via_api=False) -> list[str]:
        return cls._bulk_response(
            mailroom.get_client().ticket_add_note(org, user, tickets, note, via="api" if via_api else "ui")
        )

    @classmethod
    def bulk_change_topic(cls, org, user: User, tickets: list, topic: Topic, *, via_api=False) -> list[str]:
        return cls._bulk_response(
            mailroom.get_client().ticket_change_topic(org, user, tickets, topic, via="api" if via_api else "ui")
        )

    @classmethod
    def bulk_close(cls, org, user, tickets, *, via_api=False) -> list[str]:
        return cls._bulk_response(
            mailroom.get_client().ticket_close(org, user, tickets, via="api" if via_api else "ui")
        )

    @classmethod
    def bulk_reopen(cls, org, user, tickets, *, via_api=False) -> list[str]:
        return cls._bulk_response(
            mailroom.get_client().ticket_reopen(org, user, tickets, via="api" if via_api else "ui")
        )

    @classmethod
    def _bulk_response(cls, resp: dict) -> list[str]:
        return resp.get("changed_uuids", [])

    @classmethod
    def get_accessible(cls, org, user):
        """
        Gets the tickets in the org that the given user is allowed to view. Access is decided purely by topic: staff and
        users whose team grants all topics can view every ticket, and an operator on a topic-restricted team can view only
        tickets in their team's topics - including when a ticket in another topic is assigned to them. A user with no
        membership in the org can view nothing - we fail closed rather than exposing the whole workspace.

        Keeping this a topic-only rule is deliberate: topics are few and bounded per org, so it's a restriction that
        other systems (e.g. message search) can enforce in their own queries.
        """
        qs = org.tickets.all()

        restricted = Topic.get_restriction(org, user)
        if restricted is not None:
            qs = qs.filter(topic__in=restricted)

        return qs

    @classmethod
    def get_assignee_count(cls, org, user, topics, status: str) -> int:
        """
        Gets the count of tickets assigned to the given user across the given topics and status.
        """
        return org.counts.filter(scope__in=[f"tickets:{status}:{t.id}:{user.id if user else 0}" for t in topics]).sum()

    @classmethod
    def get_status_count(cls, org, topics, status: str) -> int:
        """
        Gets the count across the given topics and status.
        """
        return org.counts.prefix([f"tickets:{status}:{t.id}:" for t in topics]).sum()

    @classmethod
    def get_topic_counts(cls, org, topics, status: str, *, using: str = "default") -> dict[Topic, int]:
        """
        Gets the count for each topic and the given status.
        """

        # count scopes are stored as 'tickets:<status>:<topic-id>:<assignee-id>' so get all counts with the prefix
        # 'tickets:<status>:' and group by topic-id extracted as the 3rd split part.
        counts = (
            org.counts.using(using)
            .prefix(f"tickets:{status}:")
            .annotate(topic_id=Cast(SplitPart(F("scope"), Value(":"), Value(3)), output_field=models.IntegerField()))
            .values_list("topic_id")
            .annotate(count_sum=Sum("count"))
        )
        by_topic_id = {c[0]: c[1] for c in counts}
        return {t: by_topic_id.get(t.id, 0) for t in topics}

    def __str__(self):
        return f"Ticket[uuid={self.uuid}, topic={self.topic.name}]"

    class Meta:
        indexes = [
            # used by the All folder - status is descending so that a forward scan yields the ticket UI's
            # display order of open ('O') before closed ('C'), then most recent activity.
            #
            # both the column order and the descending directions of these two indexes are load-bearing for the
            # folder view's keyset cursor (the RawSQL row comparison in tickets/views.py) - it relies on a forward
            # scan of the index already being in display order, so changing either the order of the columns or
            # their directions silently degrades folder paging to sort-based plans.
            models.Index(name="tickets_org_status_desc", fields=["org", "-status", "-last_activity_on", "-id"]),
            # used by the Unassigned and Mine folders
            models.Index(
                name="tickets_org_assign_status_desc",
                fields=["org", "assignee", "-status", "-last_activity_on", "-id"],
            ),
            # used by API tickets endpoint hence the ordering, and general fetching by org or contact
            models.Index(name="tickets_api_by_org", fields=["org", "-modified_on", "-id"]),
            models.Index(name="tickets_api_by_contact", fields=["contact", "-modified_on", "-id"]),
        ]
        constraints = [
            # a contact can only have one ticket that isn't closed
            models.UniqueConstraint(
                name="tickets_contact_single_active", fields=("contact",), condition=Q(status__in=("P", "O"))
            ),
            # closed tickets have a close time and outcome, and tickets that aren't closed don't
            models.CheckConstraint(
                name="tickets_closed_fields",
                condition=(
                    Q(status="C", closed_on__isnull=False, outcome__isnull=False)
                    | Q(status__in=("P", "O"), closed_on__isnull=True, outcome__isnull=True)
                ),
            ),
        ]


class TicketFolder(metaclass=ABCMeta):
    slug = None
    name = None
    icon = None
    verbose_name = None
    restrict_topics = None

    def get_icon(self, count) -> str:
        return self.icon

    @abstractmethod
    def get_open_count(self, org, user, topics) -> int:  # pragma: no cover
        """
        Gets the count of open tickets in this folder for the given user, across the given topics they can access.
        """

    def get_queryset(self, org, user, *, ordered: bool, oldest_first: bool = False):
        qs = Ticket.get_accessible(org, user) if self.restrict_topics else org.tickets.all()

        if ordered and oldest_first:
            # the ticket UI's oldest first order: only open tickets, least recent activity first - with status fixed
            # this reads the same indexes as the default order, backwards
            qs = qs.filter(status=Ticket.STATUS_OPEN).order_by("last_activity_on", "id")
        elif ordered:
            # the ticket UI's display order: open ('O' > 'C') before closed, then most recent activity - for
            # status filtered fetches the leading term is constant so this is just most recent activity
            qs = qs.order_by("-status", "-last_activity_on", "-id")

        return qs.select_related("topic", "assignee").prefetch_related("contact")

    @classmethod
    def from_slug(cls, org, user, slug_or_uuid: str):
        if is_uuid(slug_or_uuid):
            topic = Topic.get_accessible(org, user).filter(uuid=slug_or_uuid).first()
            if topic:
                return TopicFolder(topic)

        return FOLDERS.get(slug_or_uuid, None)

    @classmethod
    def all(cls):
        return FOLDERS


class MineFolder(TicketFolder):
    """
    Tickets assigned to the current user.
    """

    slug = "mine"
    name = _("My Tickets")
    icon = "tickets_mine"
    restrict_topics = True

    def get_icon(self, count) -> str:
        return self.icon if count else "tickets_mine_done"

    def get_open_count(self, org, user, topics) -> int:
        return Ticket.get_assignee_count(org, user, topics, Ticket.STATUS_OPEN)

    def get_queryset(self, org, user, *, ordered: bool, oldest_first: bool = False):
        return super().get_queryset(org, user, ordered=ordered, oldest_first=oldest_first).filter(assignee=user)


class UnassignedFolder(TicketFolder):
    """
    Tickets not assigned to any user.
    """

    slug = "unassigned"
    name = _("Unassigned")
    verbose_name = _("Unassigned Tickets")
    icon = "tickets_unassigned"
    restrict_topics = True

    def get_open_count(self, org, user, topics) -> int:
        return Ticket.get_assignee_count(org, None, topics, Ticket.STATUS_OPEN)

    def get_queryset(self, org, user, *, ordered: bool, oldest_first: bool = False):
        return super().get_queryset(org, user, ordered=ordered, oldest_first=oldest_first).filter(assignee=None)


class AllFolder(TicketFolder):
    """
    All tickets the user can access.
    """

    slug = "all"
    name = _("All")
    verbose_name = _("All Tickets")
    icon = "tickets_all"
    restrict_topics = True

    def get_open_count(self, org, user, topics, assignee=None) -> int:
        # filtered to one user's tickets, it's their count
        if assignee:
            return Ticket.get_assignee_count(org, assignee, topics, Ticket.STATUS_OPEN)
        return Ticket.get_status_count(org, topics, Ticket.STATUS_OPEN)


FOLDERS = {f.slug: f() for f in TicketFolder.__subclasses__()}


class TopicFolder(TicketFolder):
    """
    Wraps a topic so we can use it like a folder.
    """

    def __init__(self, topic: Topic):
        self.slug = topic.uuid
        self.name = topic.name
        self.topic = topic
        self.restrict_topics = False  # already filtered by a single topic

    def get_open_count(self, org, user, topics) -> int:
        return Ticket.get_topic_counts(org, [self.topic], Ticket.STATUS_OPEN)[self.topic]

    def get_queryset(self, org, user, *, ordered: bool, oldest_first: bool = False):
        return super().get_queryset(org, user, ordered=ordered, oldest_first=oldest_first).filter(topic=self.topic)


def get_daily_tallies(
    org: Org, keys_by_scope: dict, since: date, until: date, *, using: str = "default"
) -> dict[tuple[date, Any], int]:
    """
    Gets the daily totals of the given ticket tally scopes, e.g. opened:<topic>, over days from since up to until, by
    day and the key given for each scope, omitting those with no total. See BaseTally._get_daily_totals for using.
    """
    full_scopes = {f"tickets/{s}": k for s, k in keys_by_scope.items()}
    totals = OrgTally.get_daily_totals(org, list(full_scopes), since, until, using=using)
    return {(day, full_scopes[scope]): count for (day, scope), count in totals.items()}


def export_ticket_stats(org: Org, since: date, until: date) -> openpyxl.Workbook:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Tickets"
    sheet.merge_cells("A1:A2")
    sheet.cell(row=1, column=2, value="Workspace")
    sheet.merge_cells("B1:D1")
    sheet.cell(row=2, column=2, value="Opened")
    sheet.cell(row=2, column=3, value="Replies")
    sheet.cell(row=2, column=4, value="Reply Time (Secs)")

    users = list(org.users.order_by("email"))

    user_col = 5
    for user in users:
        cell = sheet.cell(row=1, column=user_col, value=str(user))
        cell.hyperlink = f"mailto:{user.email}"
        cell.style = "Hyperlink"
        sheet.merge_cells(start_row=1, start_column=user_col, end_row=1, end_column=user_col + 1)

        sheet.cell(row=2, column=user_col, value="Assigned")
        sheet.cell(row=2, column=user_col + 1, value="Replies")
        user_col += 2

    topic_ids = [0] + list(org.topics.values_list("id", flat=True))  # 0 is no topic
    team_ids = [0] + list(org.teams.values_list("id", flat=True))  # 0 is no team

    totals = get_daily_tallies(
        org,
        {
            **{f"opened:{t}": ("opened", t) for t in topic_ids},
            **{f"teamreplies:{t}": ("teamreplies", t) for t in team_ids},
            **{f"assigned:{u.id}": ("assigned", u.id) for u in users},
            **{f"userreplies:{u.id}": ("userreplies", u.id) for u in users},
            "resptime:total": ("resptime", "total"),
            "resptime:count": ("resptime", "count"),
        },
        since,
        until,
        using="readonly",
    )

    org_openings, org_replies = defaultdict(int), defaultdict(int)
    org_resptimes, org_respcounts = {}, {}
    user_assignments, user_replies = defaultdict(dict), defaultdict(dict)

    for (day, (kind, key)), count in totals.items():
        if kind == "opened":
            org_openings[day] += count
        elif kind == "teamreplies":
            org_replies[day] += count
        elif kind == "assigned":
            user_assignments[key][day] = count
        elif kind == "userreplies":
            user_replies[key][day] = count
        elif key == "total":
            org_resptimes[day] = count
        else:
            org_respcounts[day] = count

    org_respavgs = {}
    for day, total in org_resptimes.items():
        org_respavgs[day] = total // org_respcounts[day]

    day_row = 3
    for day in date_range(since, until):
        sheet.cell(row=day_row, column=1, value=day)
        sheet.cell(row=day_row, column=2, value=org_openings.get(day, 0))
        sheet.cell(row=day_row, column=3, value=org_replies.get(day, 0))
        sheet.cell(row=day_row, column=4, value=org_respavgs.get(day, ""))

        user_col = 5
        for user in users:
            sheet.cell(row=day_row, column=user_col, value=user_assignments[user.id].get(day, 0))
            sheet.cell(row=day_row, column=user_col + 1, value=user_replies[user.id].get(day, 0))
            user_col += 2

        day_row += 1

    return workbook


class TicketExport(ExportType):
    """
    Export of tickets
    """

    slug = "ticket"
    name = _("Tickets")
    download_prefix = "tickets"

    @classmethod
    def create(cls, org, user, start_date, end_date, with_fields=(), with_groups=()):
        return Export.objects.create(
            org=org,
            export_type=cls.slug,
            start_date=start_date,
            end_date=end_date,
            config={"with_fields": [f.id for f in with_fields], "with_groups": [g.id for g in with_groups]},
            created_by=user,
        )

    def write(self, export):
        headers = ["UUID", "Opened On", "Closed On", "Topic", "Assigned To"] + export.get_contact_headers()
        start_date, end_date = export.get_date_range()

        # get the ticket ids, filtered and ordered by opened on
        ticket_ids = (
            Ticket.objects.filter(org=export.org, opened_on__gte=start_date, opened_on__lte=end_date)
            .order_by("opened_on")
            .values_list("id", flat=True)
            .using("readonly")
        )

        exporter = MultiSheetExporter("Tickets", headers, export.org.timezone)
        num_records = 0

        # add tickets to the export in batches of 1k to limit memory usage
        for batch_ids in itertools.batched(ticket_ids, 1000):
            tickets = (
                Ticket.objects.filter(id__in=batch_ids)
                .order_by("opened_on")
                .prefetch_related("org", "contact", "contact__groups", "assignee", "topic")
                .using("readonly")
            )

            Contact.bulk_urn_cache_initialize(export.org, [t.contact for t in tickets], using="readonly")

            for ticket in tickets:
                values = [
                    str(ticket.uuid),
                    ticket.opened_on,
                    ticket.closed_on,
                    ticket.topic.name,
                    ticket.assignee.email if ticket.assignee else None,
                ]
                values += export.get_contact_columns(ticket.contact)

                exporter.write_row(values)

            num_records += len(tickets)

            export.modified_on = timezone.now()
            export.save(update_fields=("modified_on",))

        return *exporter.save_file(), num_records
