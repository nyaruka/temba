"""
The summaries a workspace's dashboard is made of, each read from the tallies and counts kept for it rather than by
counting rows, so the page stays quick however busy the workspace is.
"""

from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _, ngettext

from temba.campaigns.models import Campaign, CampaignEvent
from temba.channels.models import Channel, ChannelTally
from temba.flows.models import FlowRun, FlowTally
from temba.notifications.models import Incident
from temba.orgs.models import OrgTally
from temba.tickets.models import Ticket

# the org tallies of messages, which unlike the channel ones are kept forever
MSG_SCOPES_IN = ("msgs/text:in", "msgs/voice:in")
MSG_SCOPES_OUT = ("msgs/text:out", "msgs/voice:out")

# how new contacts came to exist, each of which is tallied apart
CONTACT_SOURCES = ("inbound", "ui", "api", "import", "other")

# the largest change shown as a percentage, beyond which it's just more than this
MAX_CHANGE = 999


def get_days(since: date, num_days: int) -> list[date]:
    return [since + timedelta(days=d) for d in range(num_days)]


def get_change(current: int, previous: int, *, higher_is_better: bool = True) -> dict | None:
    """
    A change from the previous period as plain text with an arrow and the tone of whether it's better or worse, e.g.
    {"text": "↑ 12%", "tone": "good"}, or None if there's nothing to compare with. A small change is just steady.
    """
    if not previous:
        return None

    percent = (current - previous) / previous * 100
    if abs(percent) < 1:
        return {"text": _("Steady"), "tone": ""}

    arrow = "↑" if percent > 0 else "↓"
    amount = f">{MAX_CHANGE}%" if abs(percent) > MAX_CHANGE else f"{round(abs(percent))}%"

    # colored for whether it's better or worse, as the activity chart colors its changes
    better = (percent > 0) == higher_is_better
    return {"text": f"{arrow} {amount}", "tone": "good" if better else "bad"}


def get_rough_duration(seconds: float) -> str:
    """
    A duration rounded to read easily, e.g. "5 minutes", "3 hours" or "2 days"
    """
    minutes = round(seconds / 60)
    if minutes < 60:
        count = max(minutes, 1)
        return ngettext("%(count)d minute", "%(count)d minutes", count) % {"count": count}
    hours = round(seconds / 3600)
    if hours < 48:
        return ngettext("%(count)d hour", "%(count)d hours", hours) % {"count": hours}
    days = round(seconds / 86400)
    return ngettext("%(count)d day", "%(count)d days", days) % {"count": days}


class WorkspaceSummary:
    """
    Reads what a workspace's dashboard shows about it
    """

    ACTIVITY_DAYS = 30  # the period the cards total
    CHART_DAYS = 90  # the period of the activity chart
    FLOW_DAYS = 14  # flows are summarized over a shorter period, as their daily tallies are per flow
    TOP_FLOWS = 5
    WAITING_TICKETS = 5

    # the share of sent messages which failed from which the messages card says so, and goes amber
    FAILURES_SHOWN_RATE = 0.01
    FAILURES_WARN_RATE = Channel.FAILURE_RATE_DEGRADED

    def __init__(self, org):
        self.org = org
        self.today = timezone.now().date()

    # ------------------------------------------------------------------------------------------------------------------
    # messages
    # ------------------------------------------------------------------------------------------------------------------

    def get_messages(self) -> dict:
        """
        Messages over the last CHART_DAYS for the activity chart, and their totals over the last ACTIVITY_DAYS compared
        with the ACTIVITY_DAYS before them for the messages card
        """
        series = self.get_message_series(self.CHART_DAYS)
        days = self.ACTIVITY_DAYS
        received, sent = series["in"][-days:], series["out"][-days:]
        total = sum(received) + sum(sent)
        previous = sum(series["in"][-days * 2 : -days]) + sum(series["out"][-days * 2 : -days])

        return {
            "days": days,
            "received": sum(received),
            "sent": sum(sent),
            "total": total,
            "change": get_change(total, previous),
            "series": [r + s for r, s in zip(received, sent)],
            "chart": Channel.get_activity_chart_json(series),
            "failures": self.get_failures(),
        }

    def get_message_series(self, num_days: int) -> dict:
        """
        Messages (text and voice) received and sent each day over the last num_days including today, oldest first
        """
        since = self.today - timedelta(days=num_days - 1)
        totals = OrgTally.get_daily_totals(
            self.org, [*MSG_SCOPES_IN, *MSG_SCOPES_OUT], since, self.today + timedelta(days=1)
        )

        received, sent = defaultdict(int), defaultdict(int)
        for (day, scope), count in totals.items():
            (received if scope in MSG_SCOPES_IN else sent)[day] += count

        days = get_days(since, num_days)
        return {"days": days, "in": [received[d] for d in days], "out": [sent[d] for d in days]}

    def get_failures(self) -> dict | None:
        """
        The share of the text messages sent over the last ACTIVITY_DAYS which failed, across every channel, or None if
        too few failed to be worth saying
        """
        channels = list(self.org.channels.filter(is_active=True))
        since = self.today - timedelta(days=self.ACTIVITY_DAYS - 1)
        totals = ChannelTally.get_daily_totals_by_channel(
            channels, [Channel.TALLY_TEXT_OUT, Channel.TALLY_TEXT_FAILED], since, self.today + timedelta(days=1)
        )

        sent = sum(c for (_, _, scope), c in totals.items() if scope == Channel.TALLY_TEXT_OUT)
        failed = sum(c for (_, _, scope), c in totals.items() if scope == Channel.TALLY_TEXT_FAILED)
        if not sent or failed / sent < self.FAILURES_SHOWN_RATE:
            return None

        rate = min(failed / sent, 1)
        return {
            "failed": failed,
            "rate": f"{rate * 100:.1f}%" if rate < 0.1 else f"{round(rate * 100)}%",
            "tone": "warn" if rate >= self.FAILURES_WARN_RATE else "",
        }

    # ------------------------------------------------------------------------------------------------------------------
    # channels
    # ------------------------------------------------------------------------------------------------------------------

    def get_channels(self) -> dict:
        """
        Every channel's health, worst first, and the workspace's channels as a whole as the channels card shows them
        """
        channels = list(self.org.channels.filter(is_active=True).order_by("name"))
        Channel.prefetch_health(channels)
        Channel.prefetch_activity_series(channels)

        rank = {"bad": 0, "warn": 1, "": 2, "good": 3}
        channels.sort(key=lambda c: rank.get(c.health.tone, 2))

        rows = []
        for channel in channels:
            activity = channel.get_activity_series()
            rows.append(
                {
                    "channel": channel,
                    "health": channel.health,
                    "url": reverse("channels.channel_read", args=[channel.uuid]),
                    "series": [i + o for i, o in zip(activity["in"], activity["out"])],
                    "total": sum(activity["in"]) + sum(activity["out"]),
                }
            )

        bad = [r for r in rows if r["health"].tone == "bad"]
        warn = [r for r in rows if r["health"].tone == "warn"]
        ready = [r for r in rows if r["health"].tone == "good"]

        if not rows:
            tone, value, note = "", _("None"), _("Add a channel to start sending and receiving messages.")
        elif bad:
            tone = "bad"
            value = ngettext("%(count)d unhealthy", "%(count)d unhealthy", len(bad)) % {"count": len(bad)}
            note = ", ".join(r["channel"].name for r in bad[:2])
        elif warn:
            tone = "warn"
            value = ngettext("%(count)d needs a look", "%(count)d need a look", len(warn)) % {"count": len(warn)}
            note = ", ".join(r["channel"].name for r in warn[:2])
        elif ready:
            tone = "good"
            value = _("All ready") if len(ready) > 1 else _("Ready")
            note = ngettext(
                "%(count)d channel sending and receiving", "%(count)d channels sending and receiving", len(ready)
            ) % {"count": len(ready)}
        else:
            tone, value = "", _("Disabled")
            note = _("No channels are enabled.")

        return {"rows": rows, "tone": tone, "value": value, "note": note, "total": len(rows), "problems": bad}

    # ------------------------------------------------------------------------------------------------------------------
    # flows
    # ------------------------------------------------------------------------------------------------------------------

    def get_flows(self) -> dict | None:
        """
        Responses to flows, i.e. the messages they handled, over the last FLOW_DAYS compared with the FLOW_DAYS before,
        and the most active flows with how many contacts are in each right now. None if there are no flows.
        """
        flows = list(self._get_flows().only("id", "uuid", "name", "flow_type", "has_issues"))
        if not flows:
            return None

        days = self.FLOW_DAYS
        since = self.today - timedelta(days=days * 2 - 1)
        dates = get_days(since, days * 2)
        scopes = [f"msgsin:date:{d}" for d in dates]
        status_scopes = [f"status:{FlowRun.STATUS_ACTIVE}", f"status:{FlowRun.STATUS_WAITING}"]

        totals = FlowTally.get_totals_by_flow(flows, scopes + status_scopes)
        by_flow = defaultdict(dict)
        for (flow_id, scope), count in totals.items():
            by_flow[flow_id][scope] = count

        overall = [0] * len(scopes)
        rows = []
        for flow in flows:
            counts = by_flow[flow.id]
            daily = [counts.get(s, 0) for s in scopes]
            overall = [a + b for a, b in zip(overall, daily)]
            current = daily[days:]
            active = sum(counts.get(s, 0) for s in status_scopes)

            if sum(current) or active:
                rows.append(
                    {
                        "flow": flow,
                        "url": reverse("flows.flow_editor", args=[flow.uuid]),
                        "series": current,
                        "responses": sum(current),
                        "active": active,
                    }
                )

        rows.sort(key=lambda r: (r["responses"], r["active"]), reverse=True)
        current, previous = overall[days:], overall[:days]

        return {
            "days": days,
            "count": len(flows),
            "responses": sum(current),
            "series": current,
            "change": get_change(sum(current), sum(previous)),
            "with_responses": sum(1 for r in rows if r["responses"]),
            "with_issues": sum(1 for f in flows if f.has_issues),
            "top": rows[: self.TOP_FLOWS],
        }

    def _get_flows(self):
        return self.org.flows.filter(is_active=True, is_archived=False, is_system=False)

    def get_in_flows(self) -> int:
        """
        How many contacts are in a flow right now, i.e. the active and waiting runs of every flow
        """
        flows = list(self._get_flows().only("id"))
        scopes = [f"status:{FlowRun.STATUS_ACTIVE}", f"status:{FlowRun.STATUS_WAITING}"]
        return sum(FlowTally.get_totals_by_flow(flows, scopes).values())

    # ------------------------------------------------------------------------------------------------------------------
    # tickets
    # ------------------------------------------------------------------------------------------------------------------

    def get_tickets(self) -> dict:
        """
        Open tickets, how many have nobody on them, how many were opened over the last ACTIVITY_DAYS and how long they
        took to get a first reply, and those that have waited longest
        """
        topics = list(self.org.topics.filter(deleted_on=None))
        open_count = Ticket.get_status_count(self.org, topics, Ticket.STATUS_OPEN)
        unassigned = Ticket.get_assignee_count(self.org, None, topics, Ticket.STATUS_OPEN)

        days = self.ACTIVITY_DAYS
        since = self.today - timedelta(days=days * 2 - 1)
        topic_ids = [0] + list(self.org.topics.values_list("id", flat=True))
        scopes = [f"tickets/opened:{t}" for t in topic_ids] + ["tickets/resptime:total", "tickets/resptime:count"]
        totals = OrgTally.get_daily_totals(self.org, scopes, since, self.today + timedelta(days=1))

        opened, resp_total, resp_count = defaultdict(int), 0, 0
        current_since = self.today - timedelta(days=days - 1)
        for (day, scope), count in totals.items():
            if scope.startswith("tickets/opened:"):
                opened[day] += count
            elif day >= current_since and scope == "tickets/resptime:total":
                resp_total += count
            elif day >= current_since and scope == "tickets/resptime:count":
                resp_count += count

        dates = get_days(since, days * 2)
        series = [opened[d] for d in dates]

        # the open tickets which have gone longest without anything happening on them
        waiting = []
        if open_count:
            tickets = (
                self.org.tickets.filter(status=Ticket.STATUS_OPEN)
                .select_related("contact", "topic", "assignee")
                .order_by("last_activity_on", "id")[: self.WAITING_TICKETS]
            )
            for ticket in tickets:
                waiting.append(
                    {
                        "ticket": ticket,
                        "url": f"/ticket/{'all' if ticket.assignee else 'unassigned'}/{ticket.uuid}/",
                    }
                )

        return {
            "days": days,
            "open": open_count,
            "unassigned": unassigned,
            "opened": sum(series[days:]),
            "series": series[days:],
            "change": get_change(sum(series[days:]), sum(series[:days]), higher_is_better=False),
            "response_time": get_rough_duration(resp_total / resp_count) if resp_count else None,
            "tone": "warn" if unassigned else ("good" if open_count == 0 and sum(series[days:]) else ""),
            "url": f"/ticket/{'unassigned' if unassigned else 'all'}/",
            "waiting": waiting,
        }

    # ------------------------------------------------------------------------------------------------------------------
    # campaigns
    # ------------------------------------------------------------------------------------------------------------------

    def get_campaigns(self) -> dict | None:
        """
        Active campaigns, their events and how many contacts they cover, and how many events they've sent in all. None if
        there are no active campaigns.
        """
        campaigns = list(self.org.campaigns.filter(deleted_on=None, is_archived=False).select_related("group"))
        if not campaigns:
            return None

        Campaign.prefetch_list_counts(campaigns)

        events = list(
            CampaignEvent.objects.filter(campaign__in=campaigns, is_active=True).only("id", "fire_version", "status")
        )
        fires = 0
        if events:
            fires = (
                self.org.counts.filter(scope__in=[f"campfires:{e.id}:{e.fire_version}" for e in events]).aggregate(
                    total=Sum("count")
                )["total"]
                or 0
            )

        return {
            "count": len(campaigns),
            "events": len(events),
            "scheduling": sum(1 for e in events if e.status == CampaignEvent.STATUS_SCHEDULING),
            "contacts": sum(c.get_contact_count() for c in {c.group_id: c for c in campaigns}.values()),
            "fires": fires,
        }

    # ------------------------------------------------------------------------------------------------------------------
    # contacts
    # ------------------------------------------------------------------------------------------------------------------

    def get_contacts(self) -> dict:
        """
        How many contacts the workspace has, and how many were added over the last ACTIVITY_DAYS compared with the
        ACTIVITY_DAYS before
        """
        days = self.ACTIVITY_DAYS
        since = self.today - timedelta(days=days * 2 - 1)
        totals = OrgTally.get_daily_totals(
            self.org, [f"contacts/new:{s}" for s in CONTACT_SOURCES], since, self.today + timedelta(days=1)
        )

        added = defaultdict(int)
        for (day, _scope), count in totals.items():
            added[day] += count

        series = [added[d] for d in get_days(since, days * 2)]
        return {
            "days": days,
            "total": self.org.get_contact_count(),
            "added": sum(series[days:]),
            "series": series[days:],
            "change": get_change(sum(series[days:]), sum(series[:days])),
        }

    # ------------------------------------------------------------------------------------------------------------------
    # today, which the page keeps up to date
    # ------------------------------------------------------------------------------------------------------------------

    def get_today(self) -> dict:
        """
        Today's activity so far, read again every so often by the page to keep it live
        """
        topic_ids = [0] + list(self.org.topics.values_list("id", flat=True))
        ticket_scopes = [f"tickets/opened:{t}" for t in topic_ids]
        contact_scopes = [f"contacts/new:{s}" for s in CONTACT_SOURCES]
        scopes = [*MSG_SCOPES_IN, *MSG_SCOPES_OUT, *contact_scopes, *ticket_scopes]

        totals = OrgTally.get_daily_totals(self.org, scopes, self.today, self.today + timedelta(days=1))
        by_scope = {scope: count for (_day, scope), count in totals.items()}

        return {
            "received": sum(by_scope.get(s, 0) for s in MSG_SCOPES_IN),
            "sent": sum(by_scope.get(s, 0) for s in MSG_SCOPES_OUT),
            "contacts": sum(by_scope.get(s, 0) for s in contact_scopes),
            "tickets": sum(by_scope.get(s, 0) for s in ticket_scopes),
            "in_flows": self.get_in_flows(),
        }

    # ------------------------------------------------------------------------------------------------------------------
    # problems
    # ------------------------------------------------------------------------------------------------------------------

    def get_incidents(self) -> list:
        """
        Ongoing incidents other than those about channels, which the channels already speak for
        """
        return list(Incident.objects.filter(org=self.org, ended_on=None, channel=None).order_by("-started_on")[:3])
