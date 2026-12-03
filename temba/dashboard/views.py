from collections import defaultdict
from datetime import datetime, timedelta

from smartmin.views import SmartTemplateView

from django.db.models import Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.channels.models import Channel
from temba.orgs.models import Org, OrgTally
from temba.orgs.views.mixins import OrgPermsMixin
from temba.utils.views.mixins import ChartViewMixin, SpaMixin

from .summary import WorkspaceSummary

SCOPE_TEXT_IN = "msgs/text:in"
SCOPE_TEXT_OUT = "msgs/text:out"


class Home(SpaMixin, OrgPermsMixin, SmartTemplateView):
    """
    The main dashboard view
    """

    title = _("Dashboard")
    permission = "orgs.org_dashboard"
    template_name = "dashboard/home.html"
    menu_path = "/settings/dashboard"


class MessageHistory(OrgPermsMixin, ChartViewMixin, SmartTemplateView):
    """
    Endpoint to expose message history by day as JSON for temba-chart
    """

    permission = "orgs.org_dashboard"
    default_chart_period = (-timedelta(days=30), timedelta(days=1))

    def get_chart_data(self, since, until) -> tuple[list, list]:
        org = self.request.org
        orgs = list(Org.objects.filter(Q(id=org.id) | Q(parent=org)))

        # collect all dates and values by scope across our workspaces, including the until day
        dates_set = set()
        values_by_scope = {SCOPE_TEXT_IN: defaultdict(int), SCOPE_TEXT_OUT: defaultdict(int)}

        daily_totals = OrgTally.get_daily_totals_by_org(orgs, list(values_by_scope), since, until + timedelta(days=1))
        for (_org_id, day, scope), count in daily_totals.items():
            dates_set.add(day)
            values_by_scope[scope][day] += count

        labels = sorted(list(dates_set))

        return [d.strftime("%Y-%m-%d") for d in labels], [
            {
                "label": _("Incoming"),
                "data": [values_by_scope[SCOPE_TEXT_IN].get(d, 0) for d in labels],
            },
            {
                "label": _("Outgoing"),
                "data": [values_by_scope[SCOPE_TEXT_OUT].get(d, 0) for d in labels],
            },
        ]


class WorkspaceStats(OrgPermsMixin, SmartTemplateView):
    permission = "orgs.org_dashboard"

    def get_period(self):
        """Get the date range from request parameters or use defaults"""
        since = self.request.GET.get("since")
        until = self.request.GET.get("until")

        if since:
            since = datetime.fromisoformat(since.replace("Z", "+00:00")).date()
        else:
            since = timezone.now().date() - timedelta(days=30)

        if until:
            until = datetime.fromisoformat(until.replace("Z", "+00:00")).date()
        else:
            until = timezone.now().date()

        return since, until

    def render_to_response(self, context, **response_kwargs):
        org = self.request.org
        orgs = list(Org.objects.filter(Q(id=org.id) | Q(parent=org)).order_by("id"))

        since, until = self.get_period()

        categories = []
        inbound = []
        outbound = []

        totals = defaultdict(int)
        daily_totals = OrgTally.get_daily_totals_by_org(
            orgs, [SCOPE_TEXT_IN, SCOPE_TEXT_OUT], since, until + timedelta(days=1)
        )
        for (org_id, _day, scope), count in daily_totals.items():
            totals[(org_id, scope)] += count

        for org in orgs:
            inbound_count, outbound_count = totals[(org.id, SCOPE_TEXT_IN)], totals[(org.id, SCOPE_TEXT_OUT)]

            # ignore orgs with no activity in this period
            if not inbound_count and not outbound_count:
                continue

            categories.append(org.name)
            inbound.append(inbound_count)
            outbound.append(outbound_count)

        return JsonResponse(
            {
                "period": [since, until],
                "data": {
                    "labels": categories,
                    "datasets": [{"label": _("Incoming"), "data": inbound}, {"label": _("Outgoing"), "data": outbound}],
                },
            }
        )


class Workspace(SpaMixin, OrgPermsMixin, SmartTemplateView):
    """
    The workspace's dashboard: how its messaging, channels, flows, tickets, campaigns and contacts are going, with
    anything that needs attention at the top. Each summary links to where it can be looked into, and today's activity
    is kept up to date while the page is open.
    """

    permission = "orgs.org_read"
    template_name = "dashboard/workspace.html"
    menu_path = "/dashboard"

    # the messages sheet reads better narrower than the full width of the window
    NARROW_SHEET_WIDTH = 960

    def derive_title(self):
        return _("%(workspace)s Dashboard") % {"workspace": self.request.org.name}

    def get_sheets(self) -> dict:
        return {
            "activity": {
                "url": reverse("dashboard.dashboard_activity"),
                "header": _("%(workspace)s Messages") % {"workspace": self.request.org.name},
                "width": self.NARROW_SHEET_WIDTH,
            }
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        org = self.request.org
        summary = WorkspaceSummary(org)

        context["sheets"] = self.get_sheets()
        context["messages"] = summary.get_messages()
        context["channels"] = summary.get_channels()
        context["contacts"] = summary.get_contacts()
        context["today"] = summary.get_today()
        context["incidents"] = summary.get_incidents()

        if self.has_org_perm("flows.flow_list"):
            context["flows"] = summary.get_flows()
        if self.has_org_perm("tickets.ticket_list"):
            context["tickets"] = summary.get_tickets()
        if self.has_org_perm("campaigns.campaign_list"):
            context["campaigns"] = summary.get_campaigns()
        return context


class Today(OrgPermsMixin, SmartTemplateView):
    """
    Today's activity so far as JSON, which the workspace dashboard reads every so often to stay live
    """

    permission = "orgs.org_read"

    def render_to_response(self, context, **response_kwargs):
        return JsonResponse(WorkspaceSummary(self.request.org).get_today())


class Activity(SpaMixin, OrgPermsMixin, SmartTemplateView):
    """
    The workspace's messages by day and month, shown in a sheet from its dashboard
    """

    permission = "orgs.org_read"
    template_name = "dashboard/activity.html"

    # how far back the period can be browsed, and the days before that a period can be compared with
    BROWSE_DAYS = 365
    COMPARE_DAYS = 365

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        org = self.request.org
        summary = WorkspaceSummary(org)

        series = summary.get_message_series(self.BROWSE_DAYS + self.COMPARE_DAYS + 1)
        context["chart"] = Channel.get_activity_chart_json(series)
        context["chart_min"] = max(
            timezone.localdate(org.created_on), timezone.now().date() - timedelta(days=self.BROWSE_DAYS)
        )

        # every month back to this month last year, newest first, with each one's share of the busiest
        by_month = defaultdict(lambda: {"received": 0, "sent": 0})
        for day, received, sent in zip(series["days"][-400:], series["in"][-400:], series["out"][-400:]):
            if day >= context["chart_min"].replace(day=1):
                month = by_month[day.replace(day=1)]
                month["received"] += received
                month["sent"] += sent

        months = [{"month_start": m, **c, "total": c["received"] + c["sent"]} for m, c in by_month.items()]
        months.sort(key=lambda m: m["month_start"], reverse=True)
        top = max((m["total"] for m in months), default=0)
        for month in months:
            month["share"] = round(100 * month["total"] / top) if top else 0

        context["monthly_counts"] = months[:13]
        return context
