from collections import defaultdict
from datetime import timedelta

from smartmin.views import SmartCRUDL, SmartListView, SmartTemplateView, SmartUpdateView

from django import forms
from django.db import models
from django.db.models.aggregates import Max
from django.db.models.expressions import RawSQL
from django.db.models.functions import Lower
from django.http import Http404, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _, ngettext

from temba import mailroom
from temba.channels.models import ChannelLog
from temba.contacts.models import URN, ContactURN
from temba.msgs.models import Msg
from temba.orgs.models import Invitation, Org, OrgRole
from temba.orgs.views.base import (
    BaseCreateModal,
    BaseDeleteModal,
    BaseExportModal,
    BaseListView,
    BaseMenuView,
    BaseUpdateModal,
)
from temba.orgs.views.mixins import OrgObjPermsMixin, OrgPermsMixin, RequireFeatureMixin
from temba.users.models import User
from temba.utils import json
from temba.utils.dates import datetime_to_timestamp, timestamp_to_datetime
from temba.utils.export import response_from_workbook
from temba.utils.fields import InputWidget
from temba.utils.uuid import UUID_REGEX, is_uuid
from temba.utils.views.mixins import (
    ChartViewMixin,
    ComponentFormMixin,
    ContextMenuMixin,
    ModalFormMixin,
    ScopedUpdateMixin,
    SpaMixin,
)

from .forms import ShortcutForm, TeamForm, TopicForm
from .models import (
    AllFolder,
    MineFolder,
    Shortcut,
    Team,
    Ticket,
    TicketExport,
    TicketFolder,
    Topic,
    TopicFolder,
    export_ticket_stats,
    get_daily_tallies,
)


def shortcuts_url(org) -> str:
    """
    Where shortcut CRUD lands: the fixed shortcuts page for agent orgs, the plain list otherwise.
    """
    if Org.FEATURE_AGENTS in org.features:
        return reverse("knowledge.knowledgesource_shortcuts")

    return reverse("tickets.shortcut_list")


class SearchMixin:
    """
    Mounts cross-ticket search (see tickets/search.html) on a page in the tickets section. The search button is part of
    the section menu (see TicketCRUDL.Menu) rather than any one page, so every page there needs to be able to open it.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # cross-ticket search is only available to users who can access all topics (see TicketCRUDL.Search)
        context["can_search"] = (
            self.has_org_perm("tickets.ticket_list")
            and Topic.get_restriction(self.request.org, self.request.user) is None
        )
        return context


class ShortcutCRUDL(SmartCRUDL):
    model = Shortcut
    actions = ("create", "update", "delete", "list")

    class Create(BaseCreateModal):
        form_class = ShortcutForm

        def save(self, obj):
            return Shortcut.create(self.request.org, self.request.user, obj.name, obj.text)

        def get_success_url(self):
            return shortcuts_url(self.request.org)

    class Update(BaseUpdateModal):
        form_class = ShortcutForm

        def post_save(self, obj):
            obj = super().post_save(obj)
            obj.mark_knowledge_pending()
            return obj

        def get_success_url(self):
            return shortcuts_url(self.request.org)

    class Delete(BaseDeleteModal):
        cancel_url = "@tickets.shortcut_list"

        def get_redirect_url(self, **kwargs):
            return shortcuts_url(self.request.org)

    class List(SpaMixin, SearchMixin, ContextMenuMixin, OrgPermsMixin, SmartTemplateView):
        """
        The shortcuts page for orgs without the agents feature (they get the knowledge one) - the same component
        driven list, fetching its shortcuts from the internal API.
        """

        title = _("Shortcuts")
        menu_path = "/ticket/shortcuts"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["shortcuts_endpoint"] = f"{reverse('api.internal.shortcuts')}.json"
            return context

        def build_context_menu(self, menu):
            if self.has_org_perm("tickets.shortcut_create"):
                menu.add_modax(
                    _("New"),
                    "new-shortcut",
                    reverse("tickets.shortcut_create"),
                    title=_("New Shortcut"),
                    as_button=True,
                )


class TopicCRUDL(SmartCRUDL):
    model = Topic
    actions = ("create", "update", "delete")

    class Create(BaseCreateModal):
        form_class = TopicForm
        success_url = "hide"

        def save(self, obj):
            return Topic.create(self.request.org, self.request.user, obj.name)

    class Update(BaseUpdateModal):
        form_class = TopicForm
        success_url = "hide"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)

            # the topic is deleted from here rather than from a menu of its own
            if self.has_org_perm("tickets.topic_delete"):
                context["delete_url"] = reverse("tickets.topic_delete", args=[self.object.uuid])
                context["delete_label"] = _("Delete topic")
                context["delete_title"] = _("Delete Topic")
            return context

    class Delete(BaseDeleteModal):
        cancel_url = "@tickets.ticket_list"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["has_tickets"] = self.object.tickets.exists()
            return context

        def get_redirect_url(self, **kwargs):
            return f"/ticket/{self.request.org.default_topic.uuid}/"


class TeamCRUDL(SmartCRUDL):
    model = Team
    actions = ("create", "update", "delete", "list")

    class Create(RequireFeatureMixin, BaseCreateModal):
        require_feature = Org.FEATURE_TEAMS
        form_class = TeamForm
        success_url = "@tickets.team_list"

        def save(self, obj):
            return Team.create(
                self.request.org,
                self.request.user,
                obj.name,
                topics=self.form.cleaned_data["topics"],
                all_topics=self.form.cleaned_data["all_topics"],
            )

    class Update(BaseUpdateModal):
        form_class = TeamForm
        success_url = "id@orgs.user_team"

    class Delete(BaseDeleteModal):
        cancel_url = "id@orgs.user_team"
        redirect_url = "@tickets.team_list"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["has_agents"] = self.object.get_users().exists()
            context["has_invitations"] = self.object.invitations.filter(status=Invitation.STATUS_PENDING).exists()
            return context

    class List(RequireFeatureMixin, SpaMixin, ContextMenuMixin, BaseListView):
        require_feature = Org.FEATURE_TEAMS
        menu_path = "/settings/teams"

        def derive_queryset(self, **kwargs):
            return super().derive_queryset(**kwargs).order_by(Lower("name"))

        def build_context_menu(self, menu):
            if self.has_org_perm("tickets.team_create") and not self.is_limit_reached:
                menu.add_modax(
                    _("New"), "new-team", reverse("tickets.team_create"), title=_("New Team"), as_button=True
                )

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)

            # annotate each team with its user count
            for team in context["object_list"]:
                team.user_count = team.get_users().count()

            return context


class TeamScopedMixin:
    """
    Mixin for analytics views which agent users see scoped to their team. Other users, including members of the
    workspace's admin groups, see the whole workspace.
    """

    @cached_property
    def team(self):
        membership = self.request.org.get_membership(self.request.user)
        return membership.team if membership else None  # only agent memberships have a team


class TicketCRUDL(SmartCRUDL):
    model = Ticket
    actions = (
        "menu",
        "list",
        "folder",
        "search",
        "update",
        "note",
        "chart",
        "leaderboard",
        "export",
        "analytics",
        "analytics_export",
    )

    class Menu(BaseMenuView):
        def derive_menu(self):
            org = self.request.org
            user = self.request.user
            topics = Topic.get_accessible(org, user).order_by("-is_system", "name")
            counts = {f.slug: f.get_open_count(org, user, topics) for f in TicketFolder.all().values()}

            menu = []
            for folder in TicketFolder.all().values():
                menu.append(
                    {
                        "id": folder.slug,
                        "name": folder.name,
                        "icon": folder.get_icon(counts[folder.slug]),
                        "count": counts[folder.slug],
                        "href": f"/ticket/{folder.slug}/",
                    }
                )

            menu.append(self.create_divider())

            counts = Ticket.get_topic_counts(org, topics, Ticket.STATUS_OPEN)
            can_edit = self.has_org_perm("tickets.topic_update")
            topic_items = [
                {
                    "id": topic.uuid,
                    "name": topic.name,
                    "icon": "topic",
                    "count": counts[topic],
                    "href": f"/ticket/{topic.uuid}/",
                    "editable": can_edit and not topic.is_system,
                }
                for topic in topics
            ]
            topics_group = self.create_menu_item(menu_id="topics", name=_("Topics"), items=topic_items, inline=True)

            has_agents = Org.FEATURE_AGENTS in org.features
            if has_agents:
                # shortcuts and the knowledge sources live in the Knowledge section for these orgs
                menu.append(topics_group)
            else:
                menu.append(
                    self.create_menu_item(
                        menu_id="shortcuts",
                        name=_("Shortcuts"),
                        icon="shortcut",
                        count=org.shortcuts.filter(deleted_on=None).count(),
                        href="tickets.shortcut_list",
                    )
                )

            if self.has_org_perm("tickets.ticket_analytics"):
                if has_agents:
                    menu.append(self.create_divider())
                menu.append(
                    self.create_menu_item(
                        menu_id="analytics",
                        name=_("Analytics"),
                        icon="analytics",
                        href="tickets.ticket_analytics",
                    )
                )

            menu.append(self.create_space())

            # cross-ticket search is only available to users who can access all topics (see TicketCRUDL.Search)
            if self.has_org_perm("tickets.ticket_list") and Topic.get_restriction(org, user) is None:
                menu.append(self.create_event_button(_("Search"), "temba-ticket-search-show", icon="search"))

            menu.append(self.create_modax_button(_("Export"), "tickets.ticket_export", icon="export"))
            if not Topic.is_limit_reached(org):
                menu.append(
                    self.create_modax_button(
                        _("New Topic"), "tickets.topic_create", icon="add", on_submit="refreshMenu()"
                    )
                )

            if not has_agents:
                menu.append(self.create_divider())
                menu.append(topics_group)

            return menu

    class Analytics(TeamScopedMixin, SpaMixin, SearchMixin, ContextMenuMixin, OrgPermsMixin, SmartTemplateView):
        permission = "tickets.ticket_analytics"
        title = _("Analytics")
        menu_path = "/ticket/analytics"

        def build_context_menu(self, menu):
            if self.has_org_perm("tickets.ticket_analytics_export"):
                menu.add_link(_("Export Raw"), reverse("tickets.ticket_analytics_export"))

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["team"] = self.team
            context["has_teams"] = Org.FEATURE_TEAMS in self.request.org.features and not self.team
            return context

    class AnalyticsExport(OrgPermsMixin, SmartTemplateView):
        permission = "tickets.ticket_analytics_export"

        def render_to_response(self, context, **response_kwargs):
            num_days = self.request.GET.get("days", 90)
            today = timezone.now().date()
            workbook = export_ticket_stats(
                self.request.org, today - timedelta(days=num_days), today + timedelta(days=1)
            )

            return response_from_workbook(workbook, f"ticket-stats-{timezone.now().strftime('%Y-%m-%d')}.xlsx")

    class List(SpaMixin, SearchMixin, ContextMenuMixin, OrgPermsMixin, SmartListView):
        """
        A folder's tickets as a list page, which opens a ticket in a sheet over itself. The sheet is this view too: it
        renders the ticket beside the folder's list and the contact's cards. Both read their tickets from the folder
        view below.
        """

        @classmethod
        def derive_url_pattern(cls, path, action):
            folders = "|".join(TicketFolder.all().keys())
            return rf"^ticket/((?P<folder>{folders}|{UUID_REGEX.pattern})/((?P<uuid>[a-z0-9\-]+)/)?)?$"

        def derive_menu_path(self):
            folder, ticket, in_page = self.tickets_path

            # topics are nested inside their own menu group, the system folders aren't
            if isinstance(folder, TopicFolder):
                return f"/ticket/topics/{folder.slug}/"

            return f"/ticket/{folder.slug}/"

        @cached_property
        def tickets_path(self) -> tuple[TicketFolder, Ticket, bool]:
            """
            Returns tuple of folder, ticket, and whether that ticket exists in first page of tickets
            """

            org = self.request.org
            user = self.request.user

            # get requested folder, defaulting to Mine
            folder = TicketFolder.from_slug(org, user, self.kwargs.get("folder", MineFolder.slug))
            if not folder:
                raise Http404()

            # is the request for a specific ticket? (a malformed uuid is treated as not found)
            if (uuid := self.kwargs.get("uuid")) and is_uuid(uuid):
                # is the ticket in the first page of the current folder, in the order the user will see it?
                first_page_qs = folder.get_queryset(org, user, ordered=True, oldest_first=self.oldest_first)

                for ticket in list(first_page_qs[: TicketCRUDL.Folder.paginate_by]):
                    if str(ticket.uuid) == uuid:
                        return folder, ticket, True

                # if it's in the folder but further down, e.g. on a later page of the list page, keep the folder
                if ticket := folder.get_queryset(org, user, ordered=False).filter(uuid=uuid).first():
                    return folder, ticket, False

                # if not, see if we can access it in the All or Mine tickets folders and if so switch to that
                mine_folder = TicketFolder.from_slug(org, user, MineFolder.slug)
                all_folder = TicketFolder.from_slug(org, user, AllFolder.slug)
                for fallback in (mine_folder, all_folder):  # don't rebind folder, we fall back to it below
                    if ticket := fallback.get_queryset(org, user, ordered=False).filter(uuid=uuid).first():
                        return fallback, ticket, False

            return folder, None, False

        @cached_property
        def topic_editable(self) -> bool:
            folder = self.tickets_path[0]
            return (
                isinstance(folder, TopicFolder)
                and not folder.topic.is_system
                and self.has_org_perm("tickets.topic_update")
            )

        @cached_property
        def oldest_first(self) -> bool:
            # the list page opens the sheet in the order it's showing, which is otherwise the user's own
            if order := self.request.GET.get("order"):
                return order == TicketCRUDL.Folder.ORDER_OLDEST

            return self.request.user.settings.get("ticket_order") == TicketCRUDL.Folder.ORDER_OLDEST

        def get_template_names(self):
            if self.is_sheet():
                return ["tickets/ticket_sheet.html"]
            return super().get_template_names()

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)

            folder, ticket, in_page = self.tickets_path

            context["title"] = folder.name
            # the ticket the page opens its sheet on as it loads
            context["open_ticket"] = str(ticket.uuid) if ticket else ""
            context["folder"] = str(folder.slug)
            context["has_tickets"] = self.request.org.tickets.exists()
            context["msg_logs_after"] = ChannelLog.get_retention_cutoff().isoformat()
            # serialized for temba-card-layout's settings attribute
            context["card_settings"] = json.dumps(self.request.user.settings.get("contact_cards", {}))
            context["contact_urn_schemes"] = [
                {"value": value, "name": str(label)} for value, label in URN.SCHEME_CHOICES
            ]

            if ticket:
                context["nextUUID" if in_page else "uuid"] = str(ticket.uuid)

            # pass assignee filter to template if provided (a malformed uuid is ignored, same as in Folder)
            assignee_uuid = self.request.GET.get("assignee")
            if assignee_uuid and is_uuid(assignee_uuid) and isinstance(folder, AllFolder):
                context["assignee_uuid"] = assignee_uuid

            # the list's endpoint query is built the same way by the page's script, which reloads the list
            # whenever the two differ
            context["ticket_order"] = TicketCRUDL.Folder.ORDER_OLDEST if self.oldest_first else "newest"
            query = []
            if "assignee_uuid" in context:
                query.append(f"assignee={assignee_uuid}")
            if self.oldest_first:
                query.append(f"order={TicketCRUDL.Folder.ORDER_OLDEST}")
            context["tickets_query"] = f"?{'&'.join(query)}" if query else ""
            # the list page asks for its order as a sort of its own
            list_url = reverse("tickets.ticket_folder", kwargs={"folder": folder.slug})
            context["list_url"] = f"{list_url}?assignee={assignee_uuid}" if "assignee_uuid" in context else list_url

            # pass agent permission flags to template
            membership = self.request.org.get_membership(self.request.user)
            context["user_role"] = membership.role_code if membership else OrgRole.ADMINISTRATOR.code
            context["can_assign"] = membership.can_assign if membership else True
            context["can_reply_non_own"] = membership.can_reply_non_own if membership else True

            return context

        def build_context_menu(self, menu):
            folder, ticket, in_page = self.tickets_path

            # the folder's own menu, which heads its list page, can edit the topic it is
            if not self.kwargs.get("uuid") and self.topic_editable:
                menu.add_modax(
                    _("Edit"),
                    "edit-topic",
                    reverse("tickets.topic_update", args=[folder.topic.uuid]),
                    title=_("Edit Topic"),
                    on_submit="refreshMenu(); reloadContent()",
                    as_button=True,
                )

            if ticket and ticket.status == Ticket.STATUS_OPEN:
                if self.has_org_perm("tickets.ticket_note"):
                    menu.add_modax(
                        _("Add Note"),
                        "add-note",
                        f"{reverse('tickets.ticket_note', args=[ticket.uuid])}",
                    )

        def get_queryset(self, **kwargs):
            return super().get_queryset(**kwargs).none()

    class Folder(OrgPermsMixin, SmartTemplateView):
        permission = "tickets.ticket_list"
        paginate_by = 25

        # microsecond timestamp of 9999-12-31 23:59:59 - anything beyond this can't be converted to a datetime
        MAX_CURSOR = 253_402_300_799_000_000
        MAX_CHANGED = 100  # the most changed tickets a refresh reads, which clients batch to
        MAX_PAGE_SIZE = 100

        # ?order= value for the oldest first order, anything else is the default newest first
        ORDER_OLDEST = "oldest"

        # ?sort= value a list page asks for the oldest first order as, sorting on last activity
        SORT_OLDEST = "last_activity_on"

        @classmethod
        def derive_url_pattern(cls, path, action):
            folders = "|".join(TicketFolder.all().keys())
            return rf"^{path}/{action}/(?P<folder>{folders}|{UUID_REGEX.pattern})/((?P<uuid>[a-z0-9\-]+))?$"

        @cached_property
        def folder(self) -> TicketFolder:
            folder = TicketFolder.from_slug(self.request.org, self.request.user, self.kwargs["folder"])
            if not folder:
                raise Http404()

            return folder

        @cached_property
        def assignee(self):
            # filtering by assignee only applies to the All folder, and a malformed uuid is ignored
            assignee_uuid = self.request.GET.get("assignee")
            if assignee_uuid and is_uuid(assignee_uuid) and isinstance(self.folder, AllFolder):
                return User.objects.filter(uuid=assignee_uuid).first()
            return None

        @cached_property
        def oldest_first(self) -> bool:
            # the list page asks for it as a sort on last activity
            return (
                self.request.GET.get("order") == self.ORDER_OLDEST or self.request.GET.get("sort") == self.SORT_OLDEST
            )

        @cached_property
        def page_size(self) -> int:
            # a list page can ask for bigger pages than the ticket sheet's list, up to a limit
            try:
                return min(max(int(self.request.GET.get("page_size", self.paginate_by)), 1), self.MAX_PAGE_SIZE)
            except ValueError:
                return self.paginate_by

        def _get_queryset(self, *, ordered: bool, oldest_first: bool = False):
            qs = self.folder.get_queryset(
                self.request.org, self.request.user, ordered=ordered, oldest_first=oldest_first
            )
            if self.assignee:
                qs = qs.filter(assignee=self.assignee)
            return qs

        def _int_param(self, name: str) -> int:
            """
            Reads an integer query param, ignoring any non-numeric or out of range value so that a bad cursor from a
            client can't break its polling.
            """
            try:
                value = int(self.request.GET.get(name, 0))
            except ValueError:
                return 0

            return value if 0 <= value <= self.MAX_CURSOR else 0

        def get_open_count(self) -> int:
            """
            The folder's count of open tickets, as the list shows it - it's read from the folder's totals rather than
            counted, so it's cheap enough to send with every page and poll
            """
            org, user = self.request.org, self.request.user
            topics = Topic.get_accessible(org, user)
            if self.assignee:
                return self.folder.get_open_count(org, user, topics, assignee=self.assignee)
            return self.folder.get_open_count(org, user, topics)

        def _changed_param(self) -> list[str]:
            """
            Reads the tickets a client heard had changed, ignoring anything that isn't a ticket UUID
            """
            values = self.request.GET.get("tickets", "").split(",")
            return [v for v in values if is_uuid(v)][: self.MAX_CHANGED]

        def get_tickets(self) -> list:
            uuid = self.kwargs.get("uuid", None)
            changed = self._changed_param()
            after = self._int_param("after")
            before = self._int_param("before")
            before_id = self._int_param("before_id")

            # request for a specific ticket
            if uuid:
                if not is_uuid(uuid):  # malformed uuid can't match anything
                    return []

                return list(self._get_queryset(ordered=True).filter(uuid=uuid))

            # a refresh of tickets the client heard had changed - those that still belong in this folder, so the
            # client can tell which ones to update and which have left it
            if changed:
                return list(
                    self._get_queryset(ordered=False)
                    .filter(uuid__in=changed, status__in=(Ticket.STATUS_OPEN, Ticket.STATUS_CLOSED))
                    .order_by("last_activity_on", "id")
                )

            # all new activity since a previous fetch.. our indexes have status between org/assignee and
            # last_activity_on so status always needs to be constrained - as both statuses so the planner can still
            # use the index for the merged fetch
            if after:
                after = timestamp_to_datetime(after)
                qs = (
                    self._get_queryset(ordered=False)
                    .filter(last_activity_on__gt=after)
                    .order_by("last_activity_on", "id")
                    .filter(status__in=(Ticket.STATUS_OPEN, Ticket.STATUS_CLOSED))
                )

                # bounded so a long gap in polling can't return the world - the client advances its cursor and
                # polls again so it still catches up
                tickets = list(qs[: self.paginate_by])

                if len(tickets) == self.paginate_by:
                    # the client's cursor only has millisecond resolution (timestamps are serialized to JSON
                    # with milliseconds) so a full page must reach past its last row's millisecond for the
                    # cursor to advance - extend it to that boundary, and if even that doesn't get past the
                    # cursor's own millisecond (a bulk update can put a whole page inside one), don't cap
                    last = tickets[-1].last_activity_on
                    cutoff = last.replace(microsecond=(last.microsecond // 1000) * 1000) + timedelta(milliseconds=1)
                    if cutoff > after + timedelta(milliseconds=1):
                        tickets = list(qs.filter(last_activity_on__lt=cutoff))
                    else:
                        tickets = list(qs)

                return tickets

            # oldest first pages are only open tickets, least recent activity first, paged by an exact
            # (last_activity_on, id) cursor so that tickets sharing a timestamp can't be lost
            if self.oldest_first:
                qs = self._get_queryset(ordered=True, oldest_first=True)
                start, start_id = self._int_param("from"), self._int_param("from_id")
                if start and start_id:
                    qs = qs.filter(
                        RawSQL(
                            "(tickets_ticket.last_activity_on, tickets_ticket.id) > (%s, %s)",
                            (timestamp_to_datetime(start), start_id),
                            output_field=models.BooleanField(),
                        )
                    )

                return list(qs[: self.page_size])

            # pages are read in index order - open before closed, then most recent activity - and paged by an
            # exact (status, last_activity_on, id) cursor so that tickets sharing a timestamp can't be lost. The
            # status component comes from the row the previous page ended on, since a page can cross the open/closed
            # boundary; an in-flight link without it is assumed to be in the open tickets.
            qs = self._get_queryset(ordered=True)

            if before and before_id:
                before_status = self.request.GET.get("before_status")
                if before_status not in (Ticket.STATUS_OPEN, Ticket.STATUS_CLOSED):
                    before_status = Ticket.STATUS_OPEN

                qs = qs.filter(
                    RawSQL(
                        "(tickets_ticket.status, tickets_ticket.last_activity_on, tickets_ticket.id) < (%s, %s, %s)",
                        (before_status, timestamp_to_datetime(before), before_id),
                        output_field=models.BooleanField(),
                    )
                )

            return list(qs[: self.page_size])

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)

            # read before the tickets, so a client polling for activity after it can't miss anything
            context["now"] = timezone.now()

            tickets = self.get_tickets()
            context["tickets"] = tickets

            # get the last message for each contact that these tickets belong to
            contact_ids = {t.contact_id for t in tickets}
            last_msg_ids = Msg.objects.filter(contact_id__in=contact_ids).values("contact").annotate(last_msg=Max("id"))
            last_msgs = Msg.objects.filter(id__in=[m["last_msg"] for m in last_msg_ids]).select_related("created_by")

            context["last_msgs"] = {m.contact_id: m for m in last_msgs}

            # and the scheme of each contact's top URN, for the channel their avatar shows
            top_urns = (
                ContactURN.objects.filter(contact_id__in=contact_ids)
                .order_by("contact_id", "-priority", "id")
                .distinct("contact_id")
                .values_list("contact_id", "scheme")
            )
            context["schemes"] = dict(top_urns)
            return context

        def render_to_response(self, context, **response_kwargs):
            def topic_as_json(t):
                return {"uuid": str(t.uuid), "name": t.name}

            def user_as_json(u):
                return {
                    "id": u.id,
                    "first_name": u.first_name,
                    "last_name": u.last_name,
                    "email": u.email,
                    "uuid": str(u.uuid),
                }

            def msg_as_json(m):
                return {
                    "text": m.text,
                    "direction": m.direction,
                    "type": m.msg_type,
                    "created_on": m.created_on,
                    "sender": user_as_json(m.created_by) if m.created_by else None,
                    "attachments": m.attachments,
                }

            OUTCOMES = {Ticket.OUTCOME_RESOLVED: "resolved", Ticket.OUTCOME_IDLE: "idle"}

            def as_json(t):
                """
                Converts a ticket to the contact-centric format expected by our frontend components
                """
                last_msg = context["last_msgs"].get(t.contact_id)
                return {
                    "uuid": str(t.contact.uuid),
                    "name": t.contact.get_display(org=self.request.org),
                    # only contacts with a name have a first name - the rest are shown by their URN in full
                    "first_name": (t.contact.name.split() or [None])[0] if t.contact.name else None,
                    "scheme": context["schemes"].get(t.contact_id),
                    "last_seen_on": t.contact.last_seen_on,
                    "last_msg": msg_as_json(last_msg) if last_msg else None,
                    "ticket": {
                        "uuid": str(t.uuid),
                        "assignee": user_as_json(t.assignee) if t.assignee else None,
                        "topic": topic_as_json(t.topic) if t.topic else None,
                        "last_activity_on": t.last_activity_on,
                        "closed_on": t.closed_on,
                        "outcome": OUTCOMES.get(t.outcome),
                    },
                }

            # the count, and how it reads in the user's language - plural rules vary too much to apply in the browser
            count = self.get_open_count()
            count_label = ngettext("%(count)s open ticket", "%(count)s open tickets", count) % {
                "count": number_format(count, force_grouping=True)
            }
            results = {
                "results": [as_json(t) for t in context["tickets"]],
                "count": count,
                "count_label": count_label,
                "paged_by": "cursor",
            }

            # an oldest first list only loads the oldest part of a folder, so it can't take the newest activity it
            # has seen as where to poll for new activity from - it polls from when its first page was read instead
            if self.oldest_first:
                results["now"] = context["now"]

            # build up our next link if we have more - refreshes (?after= or ?tickets=) are never paged because
            # they're ordered oldest first, so a next link from the newest ticket would page backwards from an
            # arbitrary point
            is_refresh = self._int_param("after") or self._changed_param()
            if not is_refresh and len(context["tickets"]) >= self.page_size:
                last = context["tickets"][-1]

                # the uuid part of the pattern is optional so it can only be reversed by folder
                folder_url = reverse("tickets.ticket_folder", kwargs={"folder": self.folder.slug})

                if self.oldest_first:
                    next_url = (
                        f"{folder_url}?order={self.ORDER_OLDEST}"
                        f"&from={datetime_to_timestamp(last.last_activity_on)}&from_id={last.id}"
                    )
                else:
                    next_url = (
                        f"{folder_url}?before={datetime_to_timestamp(last.last_activity_on)}"
                        f"&before_id={last.id}&before_status={last.status}"
                    )
                if self.assignee:
                    next_url += f"&assignee={self.assignee.uuid}"
                if self.page_size != self.paginate_by:
                    next_url += f"&page_size={self.page_size}"

                results["next"] = next_url

            return JsonResponse(results)

    class Search(OrgPermsMixin, SmartTemplateView):
        """
        Searches message text across the tickets in this org. Only available to users who can access all of the org's
        topics - the search backend can't yet scope matches by topic, so rather than post-filter its capped results
        (which could silently return nothing for a restricted user), topic-restricted agents don't get search at all.
        """

        permission = "tickets.ticket_list"

        def has_permission(self, request, *args, **kwargs):
            return super().has_permission(request, *args, **kwargs) and (
                Topic.get_restriction(request.org, request.user) is None
            )

        def get(self, request, *args, **kwargs):
            org = request.org
            text = request.GET.get("text", "").strip()
            if not text:
                return JsonResponse({"results": []})

            matches = mailroom.get_client().msg_search(org, text, in_ticket=True)

            # resolve the tickets the matched events belong to - anything unresolvable (a ticket in another org, one
            # that no longer exists, or a malformed uuid) is dropped
            ticket_uuids = {e.get("ticket_uuid") for _, e in matches if is_uuid(e.get("ticket_uuid"))}
            tickets_by_uuid = {str(t.uuid): t for t in org.tickets.filter(uuid__in=ticket_uuids)}

            results = []
            for contact, event in matches:
                ticket = tickets_by_uuid.get(event.get("ticket_uuid"))
                if not ticket:
                    continue

                results.append(
                    {
                        "contact": {"uuid": str(contact.uuid), "name": contact.get_display(org=org)},
                        "ticket": {
                            "uuid": str(ticket.uuid),
                            "status": "open" if ticket.status == Ticket.STATUS_OPEN else "closed",
                        },
                        "event": event,
                    }
                )

            return JsonResponse({"results": results})

    class Update(ComponentFormMixin, ModalFormMixin, OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
        class Form(forms.ModelForm):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)

                self.fields["topic"].queryset = self.instance.org.topics.filter(deleted_on=None).order_by(
                    "-is_system", "name"
                )

            class Meta:
                fields = ("topic",)
                model = Ticket

        form_class = Form
        fields = ("topic",)
        slug_url_kwarg = "uuid"
        success_url = "hide"
        submit_button_name = _("Save")

    class Note(ModalFormMixin, ComponentFormMixin, OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
        """
        Creates a note for this contact
        """

        class Form(forms.ModelForm):
            note = forms.CharField(
                max_length=Ticket.MAX_NOTE_LENGTH,
                required=True,
                widget=InputWidget({"hide_label": True, "textarea": True}),
                help_text=_("Notes are never shown to the contact."),
            )

            class Meta:
                model = Ticket
                fields = ("note",)

        form_class = Form
        fields = ("note",)
        success_url = "hide"
        slug_url_kwarg = "uuid"
        submit_button_name = _("Add Note")

        def form_valid(self, form):
            self.get_object().add_note(self.request.user, note=form.cleaned_data["note"])
            return self.render_modal_response(form)

    class Chart(TeamScopedMixin, OrgPermsMixin, ChartViewMixin, SmartTemplateView):
        permission = "tickets.ticket_analytics"
        default_chart_period = (-timedelta(days=90), timedelta(days=1))

        @classmethod
        def derive_url_pattern(cls, path, action):
            return r"^%s/%s/(?P<chart>(opened|resptime|replies))/$" % (path, action)

        def get_opened_chart(self, org, since, until) -> tuple:
            topics_by_id = {t.id: t.name for t in org.topics.filter(deleted_on=None)}

            # agents on a topic-limited team only see openings in their team's topics
            if self.team and not self.team.all_topics:
                topic_ids = list(self.team.topics.values_list("id", flat=True))
            else:
                topic_ids = [0] + list(org.topics.values_list("id", flat=True))  # 0 is no topic

            counts = get_daily_tallies(org, {f"opened:{t}": t for t in topic_ids}, since, until, using="readonly")

            # collect all dates and values by topic
            dates_set = set()
            values_by_topic = defaultdict(lambda: defaultdict(int))

            for (day, topic_id), count in counts.items():
                topic_name = topics_by_id.get(topic_id, "<Unknown>")
                dates_set.add(day)
                values_by_topic[topic_name][day] += count

            # create sorted list of dates
            labels = sorted(list(dates_set))

            # create arrays of values for each topic, using 0 for missing dates
            datasets = []
            for topic_name, date_counts in values_by_topic.items():
                datasets.append({"label": topic_name, "data": [date_counts.get(date, 0) for date in labels]})

            return [d.strftime("%Y-%m-%d") for d in labels], datasets

        def get_resptime_chart(self, org, since, until) -> tuple:
            if self.team:  # response times are only tracked workspace-wide
                raise Http404()

            counts = get_daily_tallies(
                org, {"resptime:total": "total", "resptime:count": "count"}, since, until, using="readonly"
            )
            totals_by_date, counts_by_date = {}, {}
            for (day, key), count in counts.items():
                if key == "total":
                    totals_by_date[day] = count
                else:
                    counts_by_date[day] = count

            # collect all dates
            dates_set = set(totals_by_date.keys()) | set(counts_by_date.keys())
            labels = sorted(list(dates_set))

            # calculate averages for each date, use 0 if missing
            data = []
            for d in labels:
                total = totals_by_date.get(d, 0)
                count = counts_by_date.get(d, 0)
                avg = (total // count) if count else 0
                data.append(avg)

            return [d.strftime("%Y-%m-%d") for d in labels], [{"label": _("Response Time"), "data": data}]

        def get_replies_chart(self, org, since, until) -> tuple:
            # agents only see replies from their own team
            if self.team:
                counts = get_daily_tallies(org, {f"teamreplies:{self.team.id}": None}, since, until, using="readonly")
                labels = sorted(day for day, _key in counts.keys())
                return [d.strftime("%Y-%m-%d") for d in labels], [
                    {"label": self.team.name, "data": [counts[(d, None)] for d in labels]}
                ]

            teams_by_id = {t.id: t.name for t in org.teams.filter(deleted_on=None)}
            teams_by_id[0] = _("No Team")  # for users not on a team

            team_ids = [0] + list(org.teams.values_list("id", flat=True))  # including deleted teams
            counts = get_daily_tallies(org, {f"teamreplies:{t}": t for t in team_ids}, since, until, using="readonly")

            # collect all dates and values by team
            dates_set = set()
            values_by_team = defaultdict(lambda: defaultdict(int))

            for (day, team_id), count in counts.items():
                team_name = teams_by_id.get(team_id, f"Team {team_id}")
                dates_set.add(day)
                values_by_team[team_name][day] += count

            # create sorted list of dates
            labels = sorted(list(dates_set))

            # create arrays of values for each team, using 0 for missing dates
            datasets = []
            for team_name in sorted(values_by_team.keys()):
                date_counts = values_by_team[team_name]
                datasets.append({"label": team_name, "data": [date_counts.get(date, 0) for date in labels]})

            return [d.strftime("%Y-%m-%d") for d in labels], datasets

        def get_chart_data(self, since, until) -> tuple[list, list]:
            chart = self.kwargs["chart"]
            if chart == "opened":
                return self.get_opened_chart(self.request.org, since, until)
            elif chart == "resptime":
                return self.get_resptime_chart(self.request.org, since, until)
            elif chart == "replies":
                return self.get_replies_chart(self.request.org, since, until)

    class Leaderboard(TeamScopedMixin, OrgPermsMixin, ChartViewMixin, SmartTemplateView):
        permission = "tickets.ticket_analytics"

        def render_to_response(self, context, **response_kwargs):
            org = self.request.org
            since, until = self.get_chart_period()

            # agents only see responders who are on their own team
            users = org.users.all()
            if self.team:
                users = users.filter(orgmembership__org=org, orgmembership__team=self.team)
            users_by_id = {u.id: u for u in users}

            counts = get_daily_tallies(
                org, {f"userreplies:{u}": u for u in users_by_id}, since, until, using="readonly"
            )

            replies_by_user = defaultdict(int)
            for (_day, user_id), count in counts.items():
                replies_by_user[user_id] += count

            results = []
            for user_id, replies in sorted(replies_by_user.items(), key=lambda r: -r[1]):
                user = users_by_id[user_id]
                results.append({"name": str(user), "uuid": str(user.uuid), "replies": replies})

            return JsonResponse({"results": results})

    class Export(BaseExportModal):
        export_type = TicketExport
        success_url = "@tickets.ticket_list"

        def create_export(self, org, user, form):
            start_date = form.cleaned_data["start_date"]
            end_date = form.cleaned_data["end_date"]
            with_fields = form.cleaned_data["with_fields"]
            with_groups = form.cleaned_data["with_groups"]
            return TicketExport.create(
                org, user, start_date, end_date, with_fields=with_fields, with_groups=with_groups
            )
