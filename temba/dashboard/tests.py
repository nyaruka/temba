from datetime import timedelta, timezone as tzone
from unittest.mock import patch

from django_valkey import get_valkey_connection

from django.urls import reverse
from django.utils import timezone

from temba.campaigns.models import Campaign, CampaignEvent
from temba.channels.models import Channel
from temba.contacts.models import ContactField
from temba.orgs.models import Org
from temba.tests import TembaTest, cleanup

from .summary import WorkspaceSummary, get_change, get_rough_duration


class DashboardTest(TembaTest):
    def create_activity(self):
        # some message and call activity today
        today = timezone.now().date().isoformat()
        for scope, count in (("text:in", 1), ("text:out", 2), ("voice:in", 1), ("voice:out", 1)):
            self.org.org_tallies.create(scope=f"msgs/{scope}@{today}", count=count)

        # and on another workspace
        self.org2.org_tallies.create(scope=f"msgs/text:in@{today}", count=5)

    def test_dashboard_home(self):
        dashboard_url = reverse("dashboard.dashboard_home")

        # visit this page without authenticating
        response = self.client.get(dashboard_url, follow=True)

        # nope! cannot visit dashboard.
        self.assertRedirects(response, "/accounts/login/?next=%s" % dashboard_url)

        self.login(self.admin)
        response = self.client.get(dashboard_url, follow=True)

        # yep! it works
        self.assertEqual(response.request["PATH_INFO"], dashboard_url)

    def test_message_history(self):
        url = reverse("dashboard.dashboard_message_history")

        # visit this page without authenticating
        response = self.client.get(url, follow=True)

        # nope!
        self.assertRedirects(response, "/accounts/login/?next=%s" % url)

        self.login(self.admin)
        self.create_activity()
        response = self.client.get(url).json()

        # check the new temba-chart format
        self.assertIn("data", response)
        data = response["data"]
        self.assertEqual(2, len(data["datasets"]))

        # incoming messages
        self.assertEqual("Incoming", data["datasets"][0]["label"])
        self.assertEqual(1, data["datasets"][0]["data"][0])

        # outgoing messages
        self.assertEqual("Outgoing", data["datasets"][1]["label"])
        self.assertEqual(2, data["datasets"][1]["data"][0])  # test with since and until parameters
        today = timezone.now().date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)

        # test with specific date range
        response = self.client.get(url, {"since": yesterday.isoformat(), "until": tomorrow.isoformat()}).json()

        # should still get the same data since messages are from today
        data = response["data"]
        self.assertEqual(2, len(data["datasets"]))
        self.assertEqual(1, data["datasets"][0]["data"][0])  # incoming
        self.assertEqual(2, data["datasets"][1]["data"][0])  # outgoing

        # test with date range that excludes our messages
        old_date = today - timedelta(days=10)
        response = self.client.get(url, {"since": old_date.isoformat(), "until": yesterday.isoformat()}).json()

        # should get empty data
        data = response["data"]
        self.assertEqual(2, len(data["datasets"]))
        self.assertEqual(0, len(data["datasets"][0]["data"]))  # no incoming data
        self.assertEqual(0, len(data["datasets"][1]["data"]))  # no outgoing data

    def test_workspace_stats(self):
        stats_url = reverse("dashboard.dashboard_workspace_stats")

        self.create_activity()

        # create child with no activity
        self.org.features += [Org.FEATURE_CHILD_ORGS]
        self.org.create_new(self.admin, "Test Org", tzone.utc, as_child=True)

        # visit this page without authenticating
        response = self.client.get(stats_url)
        self.assertLoginRedirect(response)

        self.login(self.admin, choose_org=self.org)
        response = self.client.get(stats_url).json()

        # check the new temba-chart format
        data = response["data"]
        self.assertEqual(["Nyaruka"], data["labels"])
        self.assertEqual(2, len(data["datasets"]))
        self.assertEqual("Incoming", data["datasets"][0]["label"])
        self.assertEqual("Outgoing", data["datasets"][1]["label"])
        self.assertEqual(1, data["datasets"][0]["data"][0])  # incoming
        self.assertEqual(2, data["datasets"][1]["data"][0])  # outgoing

        # test with since and until parameters
        today = timezone.now().date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)

        # test with specific date range that includes our data
        response = self.client.get(stats_url, {"since": yesterday.isoformat(), "until": tomorrow.isoformat()}).json()

        # should get the same data since messages are from today
        data = response["data"]
        self.assertEqual(["Nyaruka"], data["labels"])
        self.assertEqual(2, len(data["datasets"]))
        self.assertEqual(1, data["datasets"][0]["data"][0])  # incoming
        self.assertEqual(2, data["datasets"][1]["data"][0])  # outgoing

        # test with date range that excludes our messages
        old_date = today - timedelta(days=10)
        response = self.client.get(stats_url, {"since": old_date.isoformat(), "until": yesterday.isoformat()}).json()

        # should get empty data since no activity in that range
        data = response["data"]
        self.assertEqual([], data["labels"])
        self.assertEqual(2, len(data["datasets"]))
        self.assertEqual([], data["datasets"][0]["data"])  # no incoming data
        self.assertEqual([], data["datasets"][1]["data"])  # no outgoing data

    @cleanup(valkey=True)
    def test_child_workspaces(self):
        history_url = reverse("dashboard.dashboard_message_history")
        stats_url = reverse("dashboard.dashboard_workspace_stats")

        self.create_activity()

        self.org.features += [Org.FEATURE_CHILD_ORGS]
        child = self.org.create_new(self.admin, "Child Org", tzone.utc, as_child=True)

        # child has flushed counts for yesterday and counts for today still in Valkey
        today = timezone.now().date()
        yesterday = today - timedelta(days=1)
        child.org_tallies.create(scope=f"msgs/text:out@{yesterday.isoformat()}", count=4)
        get_valkey_connection().hset("{tallies}:live", f"O{child.id}|msgs/text:in@{today.isoformat()}", 3)

        self.login(self.admin, choose_org=self.org)

        data = self.client.get(history_url).json()["data"]
        self.assertEqual([yesterday.isoformat(), today.isoformat()], data["labels"])
        self.assertEqual([0, 4], data["datasets"][0]["data"])  # incoming
        self.assertEqual([4, 2], data["datasets"][1]["data"])  # outgoing

        data = self.client.get(stats_url, {"since": yesterday.isoformat()}).json()["data"]
        self.assertEqual(["Nyaruka", "Child Org"], data["labels"])
        self.assertEqual([1, 3], data["datasets"][0]["data"])  # incoming
        self.assertEqual([2, 4], data["datasets"][1]["data"])  # outgoing


class WorkspaceDashboardTest(TembaTest):
    @cleanup(valkey=True)
    def test_workspace(self):
        url = reverse("dashboard.dashboard_workspace")
        today = timezone.now().date()

        # agents don't see the dashboard
        response = self.client.get(url)
        self.assertLoginRedirect(response)
        self.login(self.agent)
        self.assertEqual(403, self.client.get(url).status_code)

        # a quiet workspace still says how it's doing
        self.login(self.admin)
        response = self.client.get(url)
        self.assertEqual(200, response.status_code)
        self.assertEqual("Nyaruka Dashboard", response.context["title"])
        self.assertContains(response, "Nyaruka Dashboard")
        self.assertEqual(0, response.context["messages"]["total"])
        self.assertIsNone(response.context["messages"]["change"])
        self.assertEqual("good", response.context["channels"]["tone"])
        self.assertEqual("Ready", response.context["channels"]["value"])
        self.assertIsNone(response.context["campaigns"])
        self.assertEqual(0, response.context["tickets"]["open"])
        self.assertContains(response, "Ready")
        self.assertContains(response, "No open tickets. Nobody is waiting.")

        # messages over this period and the one before it
        for days_ago, scope, count in (
            (0, "msgs/text:in", 3),  # today, still in Valkey below as well
            (1, "msgs/text:out", 10),
            (5, "msgs/voice:in", 2),
            (35, "msgs/text:out", 5),  # the previous period
        ):
            day = today - timedelta(days=days_ago)
            self.org.org_tallies.create(scope=f"{scope}@{day.isoformat()}", count=count)
        get_valkey_connection().hset("{tallies}:live", f"O{self.org.id}|msgs/text:out@{today.isoformat()}", 4)

        # contacts added and tickets opened, one of which has been waiting a while
        self.org.org_tallies.create(scope=f"contacts/new:inbound@{today.isoformat()}", count=6)
        self.org.org_tallies.create(scope=f"tickets/opened:{self.org.default_topic.id}@{today.isoformat()}", count=2)
        self.org.org_tallies.create(scope=f"tickets/resptime:total@{today.isoformat()}", count=7200)
        self.org.org_tallies.create(scope=f"tickets/resptime:count@{today.isoformat()}", count=2)
        ann = self.create_contact("Ann", phone="+250788000001")
        bob = self.create_contact("Bob", phone="+250788000002")
        self.create_ticket(ann, opened_on=timezone.now() - timedelta(days=2))
        self.create_ticket(bob, assignee=self.agent)

        # a flow with responses and contacts in it now
        flow = self.create_flow("Registration")
        flow.tallies.create(scope=f"msgsin:date:{today - timedelta(days=1)}", count=12)
        flow.tallies.create(scope=f"msgsin:date:{today - timedelta(days=20)}", count=4)
        flow.tallies.create(scope="status:W", count=3)
        self.create_flow("Unused")

        # an active campaign
        group = self.create_group("Reporters", contacts=[ann, bob])
        campaign = Campaign.create(self.org, self.admin, "Reminders", group)
        field = self.create_field("planting_date", "Planting Date", value_type=ContactField.TYPE_DATETIME)
        event = CampaignEvent.create_flow_event(self.org, self.admin, campaign, field, 1, "D", flow)
        self.org.counts.create(scope=f"campfires:{event.id}:{event.fire_version}", count=9)

        # and a channel which is failing
        bad = self.create_channel("TG", "Broken", "5678")
        self.create_channel_tally(bad, "text:out", today - timedelta(days=1), 40)
        self.create_channel_tally(bad, "text:failed", today - timedelta(days=1), 30)

        response = self.client.get(url)
        self.assertEqual(200, response.status_code)

        messages = response.context["messages"]
        self.assertEqual(5, messages["received"])
        self.assertEqual(14, messages["sent"])
        self.assertEqual(19, messages["total"])
        self.assertEqual({"text": "↑ 280%", "tone": "good"}, messages["change"])
        self.assertEqual({"failed": 30, "rate": "75%", "tone": "warn"}, messages["failures"])
        self.assertEqual(30, len(messages["series"]))

        channels = response.context["channels"]
        self.assertEqual("bad", channels["tone"])
        self.assertEqual("1 unhealthy", channels["value"])
        self.assertEqual("Broken", channels["note"])
        self.assertEqual([bad, self.channel], [r["channel"] for r in channels["rows"]])
        self.assertContains(response, "Broken is Unhealthy")

        flows = response.context["flows"]
        self.assertEqual(12, flows["responses"])
        self.assertEqual({"text": "↑ 200%", "tone": "good"}, flows["change"])
        self.assertEqual(1, flows["with_responses"])
        self.assertEqual([flow], [r["flow"] for r in flows["top"]])

        tickets = response.context["tickets"]
        self.assertEqual(2, tickets["open"])
        self.assertEqual(1, tickets["unassigned"])
        self.assertEqual(2, tickets["opened"])
        self.assertEqual("1 hour", tickets["response_time"])
        self.assertEqual("warn", tickets["tone"])
        self.assertEqual("/ticket/unassigned/", tickets["url"])
        self.assertEqual([ann, bob], [r["ticket"].contact for r in tickets["waiting"]])

        campaigns = response.context["campaigns"]
        self.assertEqual({"count": 1, "events": 1, "scheduling": 0, "contacts": 2, "fires": 9}, campaigns)

        contacts = response.context["contacts"]
        self.assertEqual(6, contacts["added"])
        self.assertEqual(
            {"received": 3, "sent": 4, "contacts": 6, "tickets": 2, "in_flows": 3}, response.context["today"]
        )

        # editors see it too, but not the parts they can't get to
        self.login(self.editor)
        response = self.client.get(url)
        self.assertEqual(200, response.status_code)
        self.assertIn("flows", response.context)

    @cleanup(valkey=True)
    def test_today(self):
        url = reverse("dashboard.dashboard_today")
        today = timezone.now().date()

        self.assertLoginRedirect(self.client.get(url))

        self.org.org_tallies.create(scope=f"msgs/text:in@{today.isoformat()}", count=2)
        self.org.org_tallies.create(scope=f"msgs/text:in@{(today - timedelta(days=1)).isoformat()}", count=5)
        get_valkey_connection().hset("{tallies}:live", f"O{self.org.id}|msgs/voice:out@{today.isoformat()}", 3)

        self.login(self.admin)
        self.assertEqual(
            {"received": 2, "sent": 3, "contacts": 0, "tickets": 0, "in_flows": 0}, self.client.get(url).json()
        )

    def test_activity(self):
        url = reverse("dashboard.dashboard_activity")
        today = timezone.now().date()

        self.assertLoginRedirect(self.client.get(url))

        self.org.org_tallies.create(scope=f"msgs/text:in@{today.isoformat()}", count=2)
        self.org.org_tallies.create(scope=f"msgs/text:out@{today.isoformat()}", count=6)

        self.login(self.admin)
        response = self.client.get(url)
        self.assertEqual(200, response.status_code)

        months = response.context["monthly_counts"]
        self.assertEqual(today.replace(day=1), months[0]["month_start"])
        self.assertEqual((2, 6, 100), (months[0]["received"], months[0]["sent"], months[0]["share"]))

    def test_get_change(self):
        self.assertIsNone(get_change(5, 0))
        self.assertEqual({"text": "Steady", "tone": ""}, get_change(1000, 1005))
        self.assertEqual({"text": "↑ 50%", "tone": "good"}, get_change(15, 10))
        self.assertEqual({"text": "↓ 50%", "tone": "bad"}, get_change(5, 10))
        self.assertEqual({"text": "↓ 50%", "tone": "good"}, get_change(5, 10, higher_is_better=False))
        self.assertEqual({"text": "↑ >999%", "tone": "good"}, get_change(20_000, 10))

    def test_get_rough_duration(self):
        self.assertEqual("1 minute", get_rough_duration(10))
        self.assertEqual("5 minutes", get_rough_duration(300))
        self.assertEqual("3 hours", get_rough_duration(3 * 3600))
        self.assertEqual("2 days", get_rough_duration(2 * 86400))

    def test_channels_summary(self):
        def get_channels():
            return WorkspaceSummary(self.org).get_channels()

        # a channel that needs a look, e.g. one waiting for its first message
        with (
            patch.object(Channel, "_can_wait", return_value=True),
            patch.object(Channel, "_get_received", return_value=set()),
        ):
            channels = get_channels()
        self.assertEqual(
            ("warn", "1 needs a look", "Test Channel"), (channels["tone"], channels["value"], channels["note"])
        )

        # one that's switched off
        self.channel.is_enabled = False
        self.channel.save(update_fields=("is_enabled",))
        channels = get_channels()
        self.assertEqual(
            ("", "Disabled", "No channels are enabled."), (channels["tone"], channels["value"], channels["note"])
        )

        # none at all
        self.channel.is_active = False
        self.channel.save(update_fields=("is_active",))
        channels = get_channels()
        self.assertEqual(("", "None"), (channels["tone"], channels["value"]))
        self.assertEqual([], channels["rows"])
