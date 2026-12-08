from unittest.mock import call, patch

from django_valkey import get_valkey_connection

from django.urls import reverse
from django.utils import timezone

from temba.campaigns.models import Campaign, CampaignEvent
from temba.contacts.models import ContactField, ContactGroup
from temba.flows.models import (
    Flow,
    FlowRevision,
    FlowRun,
    FlowStart,
    FlowStartCount,
    FlowTally,
    FlowUserConflictException,
    FlowVersionConflictException,
)
from temba.flows.tasks import squash_flow_counts
from temba.globals.models import Global
from temba.tests import CRUDLTestMixin, TembaTest, cleanup, matchers, mock_mailroom
from temba.tests.engine import MockSessionWriter
from temba.triggers.models import Trigger


class FlowTest(TembaTest, CRUDLTestMixin):
    def setUp(self):
        super().setUp()

        self.contact = self.create_contact("Eric", phone="+250788382382")
        self.contact2 = self.create_contact("Nic", phone="+250788383383")
        self.contact3 = self.create_contact("Norbert", phone="+250788123456")
        self.contact4 = self.create_contact("Teeh", phone="+250788123457", language="por")

        self.other_group = self.create_group("Other", [])

    def test_get_unique_name(self):
        self.assertEqual("Testing", Flow.get_unique_name(self.org, "Testing"))

        # ensure checking against existing flows is case-insensitive
        testing = self.create_flow("TESTING")

        self.assertEqual("Testing 2", Flow.get_unique_name(self.org, "Testing"))
        self.assertEqual("Testing", Flow.get_unique_name(self.org, "Testing", ignore=testing))
        self.assertEqual("Testing", Flow.get_unique_name(self.org2, "Testing"))  # different org

        self.create_flow("Testing 2")

        self.assertEqual("Testing 3", Flow.get_unique_name(self.org, "Testing"))

        # ensure we don't exceed the name length limit
        self.create_flow("X" * 64)

        self.assertEqual(f"{'X' * 62} 2", Flow.get_unique_name(self.org, "X" * 64))

        # reserved names are treated as taken
        self.assertEqual("Ticket 2", Flow.get_unique_name(self.org, "Ticket"))
        self.assertTrue(Flow.is_valid_name("Tickets"))
        self.assertFalse(Flow.is_valid_name("ticket"))

        # unless they're the ignored object's existing name
        ticket = self.create_flow("Tickets")
        Flow.objects.filter(id=ticket.id).update(name="Ticket")
        ticket.refresh_from_db()
        self.assertEqual("TICKET", Flow.get_unique_name(self.org, "TICKET", ignore=ticket))
        self.assertEqual("Ticket 2", Flow.get_unique_name(self.org, "Ticket", ignore=testing))

    def test_reimport_with_reserved_name(self):
        # a flow which already has a reserved name keeps it when re-imported
        flow = self.create_flow("Tickets")
        Flow.objects.filter(id=flow.id).update(name="Ticket")
        components = self.org.resolve_dependencies([flow], [], include_triggers=False)
        export_def = self.org.export_definitions("http://rapidpro.io", components)
        export_def["flows"][0]["name"] = "Ticket"

        self.org.import_app(export_def, self.admin)

        flow.refresh_from_db()
        self.assertEqual("Ticket", flow.name)
        self.assertEqual(1, self.org.flows.filter(deleted_on=None, name__istartswith="Ticket").count())

    @mock_mailroom
    def test_publishes_asset_changed(self, mr_mocks):
        # creating a flow doesn't publish as no client acts on that
        with self.captureOnCommitCallbacks(execute=True):
            self.create_flow("Old Name")

        self.assertEqual([], mr_mocks.calls["org_publish"])

        flow = Flow.objects.get(name="Old Name")

        # a save which doesn't touch the name publishes nothing, and costs no extra queries
        with self.assertNumQueries(1):
            flow.save(update_fields=("is_archived", "modified_on"))

        self.assertEqual([], mr_mocks.calls["org_publish"])

        # nor does a name changed in memory but excluded from update_fields, as it isn't actually persisted
        flow.name = "New Name"

        with self.captureOnCommitCallbacks(execute=True):
            flow.save(update_fields=("is_archived", "modified_on"))

        self.assertEqual([], mr_mocks.calls["org_publish"])
        self.assertEqual("Old Name", Flow.objects.get(id=flow.id).name)

        # and the save which does persist it still publishes, i.e. the tracked name wasn't poisoned above
        with self.captureOnCommitCallbacks(execute=True):
            flow.save(update_fields=("name",))

        self.assertEqual(
            [
                call(
                    self.org,
                    {"type": "asset_changed", "asset": {"type": "flow", "uuid": str(flow.uuid), "name": "New Name"}},
                )
            ],
            mr_mocks.calls["org_publish"],
        )
        self.assertEqual("New Name", Flow.objects.get(id=flow.id).name)

        # a rename on an instance loaded without deleted_on costs no extra queries when the name is unchanged
        partial = Flow.objects.only("id", "name").get(id=flow.id)

        with self.assertNumQueries(1):
            partial.save(update_fields=("name",))

        self.assertEqual(1, len(mr_mocks.calls["org_publish"]))

        # soft deleting renames the flow to a tombstone but that isn't published
        with self.captureOnCommitCallbacks(execute=True):
            flow.soft_delete(self.admin)

        self.assertEqual(1, len(mr_mocks.calls["org_publish"]))

        # publishing is best effort - a mailroom failure is logged rather than raised
        flow2 = Flow.objects.get(id=self.create_flow("Other").id)
        mr_mocks.exception(ConnectionError("mailroom unreachable"))

        with self.assertLogs("temba.orgs.realtime", level="ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                flow2.name = "Other Renamed"
                flow2.save(update_fields=("name",))

        self.assertEqual("Other Renamed", Flow.objects.get(id=flow2.id).name)

    def test_clean_name(self):
        self.assertEqual("Hello", Flow.clean_name("Hello\0"))
        self.assertEqual("Hello/n", Flow.clean_name("Hello\\n"))
        self.assertEqual("Say 'Hi'", Flow.clean_name('Say "Hi"'))
        self.assertEqual("x" * 64, Flow.clean_name("x" * 100))
        self.assertEqual("a                                b", Flow.clean_name(f"a{' ' * 32}b{' ' * 32}c"))

    @mock_mailroom
    def test_archive(self, mr_mocks):
        flow = self.create_flow("Test")
        flow.archive(self.admin)

        self.assertEqual([call(self.org, flow)], mr_mocks.calls["flow_interrupt"])

        flow.refresh_from_db()
        self.assertEqual(flow.is_archived, True)
        self.assertIsNone(flow.deleted_on)

    @mock_mailroom
    def test_soft_delete(self, mr_mocks):
        global1 = Global.get_or_create(self.org, self.admin, "api_key", "API Key", "234325")
        flow = self.create_flow("Test")
        flow.global_dependencies.add(global1)
        flow.tallies.create(scope="segment:a:b", count=1)

        flow.soft_delete(self.admin)

        self.assertEqual([call(self.org, flow)], mr_mocks.calls["flow_interrupt"])

        flow.refresh_from_db()
        self.assertTrue(flow.name.startswith("deleted-"))
        self.assertFalse(flow.is_archived)
        self.assertIsNotNone(flow.deleted_on)
        self.assertEqual(0, flow.global_dependencies.count())
        self.assertEqual(0, flow.tallies.count())

    def test_get_definition(self):
        favorites = self.get_flow("favorites_v13")

        # fill the definition with junk metadata
        rev = favorites.get_current_revision()
        rev.definition["uuid"] = "Nope"
        rev.definition["name"] = "Not the name"
        rev.definition["revision"] = 1234567
        rev.definition["expire_after_minutes"] = 7654
        rev.save(update_fields=("definition",))

        # definition should use values from flow db object
        definition = favorites.get_definition()
        self.assertEqual(definition["uuid"], str(favorites.uuid))
        self.assertEqual(definition["name"], "Favorites")
        self.assertEqual(definition["revision"], 1)
        self.assertEqual(definition["expire_after_minutes"], 720)

        # when saving a new revision we overwrite metadata
        favorites.save_revision(self.admin, rev.definition)
        rev = favorites.get_current_revision()
        self.assertEqual(rev.definition["uuid"], str(favorites.uuid))
        self.assertEqual(rev.definition["name"], "Favorites")
        self.assertEqual(rev.definition["revision"], 2)
        self.assertEqual(rev.definition["expire_after_minutes"], 720)

        # can't get definition of a flow with no revisions
        favorites.revisions.all().delete()
        self.assertRaises(AssertionError, favorites.get_definition)

    def test_ensure_current_version(self):
        # importing migrates to latest spec version
        flow = self.get_flow("favorites_v13")
        self.assertEqual(Flow.CURRENT_SPEC_VERSION, flow.version_number)
        self.assertEqual(1, flow.revisions.count())

        # rewind one spec version..
        flow.version_number = "13.0.0"
        flow.save(update_fields=("version_number",))
        rev = flow.revisions.get()
        rev.definition["spec_version"] = "13.0.0"
        rev.spec_version = "13.0.0"
        rev.save(
            update_fields=(
                "definition",
                "spec_version",
            )
        )

        old_modified_on = flow.modified_on
        old_saved_on = flow.saved_on

        flow.ensure_current_version()

        # spec migration is itself a recorded change — a new revision is created with
        # the "spec" tag even if the migration is content-equivalent for this fixture
        self.assertEqual(Flow.CURRENT_SPEC_VERSION, flow.version_number)
        self.assertEqual(2, flow.revisions.count())
        latest = flow.revisions.order_by("id").last()
        self.assertEqual("system", latest.created_by.email)
        self.assertEqual({"tags": ["spec"]}, latest.changes)

        # saved on won't have been updated but modified on will
        self.assertEqual(old_saved_on, flow.saved_on)
        self.assertGreater(flow.modified_on, old_modified_on)

    def test_flow_archive_with_campaign(self):
        self.login(self.admin)
        self.get_flow("the_clinic")

        campaign = Campaign.objects.get(name="Appointment Schedule")
        flow = Flow.objects.get(name="Confirm Appointment")

        campaign_event = CampaignEvent.objects.filter(flow=flow, campaign=campaign).first()
        self.assertIsNotNone(campaign_event)

        # do not archive if the campaign is active
        Flow.apply_action_archive(self.admin, Flow.objects.filter(pk=flow.pk))

        flow.refresh_from_db()
        self.assertFalse(flow.is_archived)

        campaign.is_archived = True
        campaign.save(update_fields=("is_archived",))

        # can archive if the campaign is archived
        Flow.apply_action_archive(self.admin, Flow.objects.filter(pk=flow.pk))

        flow.refresh_from_db()
        self.assertTrue(flow.is_archived)

        campaign.is_archived = False
        campaign.save(update_fields=("is_archived",))

        flow.is_archived = False
        flow.save(update_fields=("is_archived",))

        campaign_event.deleted_on = timezone.now()
        campaign_event.save(update_fields=("deleted_on",))

        # can archive if the campaign is not archived with no active event
        Flow.apply_action_archive(self.admin, Flow.objects.filter(pk=flow.pk))

        flow.refresh_from_db()
        self.assertTrue(flow.is_archived)

    def test_flow_archive_with_ongoing_runs(self):
        self.login(self.admin)
        flow = self.create_flow("Test Flow")

        # add ongoing runs
        flow.tallies.create(scope=f"status:{FlowRun.STATUS_WAITING}", count=10)

        # do not archive if flow has ongoing runs
        Flow.apply_action_archive(self.admin, Flow.objects.filter(pk=flow.pk))

        flow.refresh_from_db()
        self.assertFalse(flow.is_archived)

        # clear the waiting runs and add only completed
        flow.tallies.all().delete()
        flow.tallies.create(scope=f"status:{FlowRun.STATUS_COMPLETED}", count=10)

        # can archive if no ongoing runs
        Flow.apply_action_archive(self.admin, Flow.objects.filter(pk=flow.pk))

        flow.refresh_from_db()
        self.assertTrue(flow.is_archived)

    def test_editor(self):
        flow = self.create_flow("Test")

        self.login(self.admin)

        flow_editor_url = reverse("flows.flow_editor", args=[flow.uuid])

        response = self.client.get(flow_editor_url)
        self.assertEqual(response.status_code, 200)

        # the editor requests revisions at the spec version of the server which served it
        self.assertContains(response, f'spec-version="{Flow.CURRENT_SPEC_VERSION}"')

        self.assertIsNone(response.context["active_start"])
        self.assertNotContains(response, "<temba-start-progress")

        # a start by a user that is still in progress is shown so it can be followed
        start = self.create_flowstart(flow, self.admin)
        response = self.client.get(flow_editor_url)
        self.assertEqual(start, response.context["active_start"])
        self.assertContains(response, "<temba-start-progress")
        self.assertContains(response, f'uuid="{start.uuid}"')
        self.assertContains(response, f'statusendpoint="{reverse("flows.flowstart_status")}?id={start.id}"')
        self.assertContains(response, f'interruptendpoint="{reverse("flows.flowstart_interrupt", args=[start.id])}"')

        # but not once it has finished
        start.status = FlowStart.STATUS_COMPLETED
        start.save(update_fields=("status",))
        response = self.client.get(flow_editor_url)
        self.assertIsNone(response.context["active_start"])
        self.assertNotContains(response, "<temba-start-progress")

        # flows that are archived can't be edited, started or simulated
        flow.is_archived = True
        flow.save(update_fields=("is_archived",))

        response = self.client.get(flow_editor_url)

        self.assertFalse(response.context["mutable"])
        self.assertFalse(response.context["can_start"])
        self.assertFalse(response.context["can_simulate"])

    def test_update_dependencies_global_keys(self):
        flow = self.create_flow("Test")
        long_key = "immunization_campaigner_skills_tasks_pco"
        self.assertGreater(len(long_key), Global.MAX_KEY_LEN)

        flow.update_dependencies(
            [
                {"type": "global", "key": "org_name"},
                {"type": "global", "key": long_key},
                {"type": "global", "key": "Bad Key"},
            ]
        )

        # valid key is created, invalid ones are skipped rather than raising
        self.assertEqual(["org_name"], list(self.org.globals.values_list("key", flat=True)))
        self.assertEqual(["org_name"], [g.key for g in flow.global_dependencies.all()])

    def test_save_revision(self):
        self.login(self.admin)
        self.client.post(
            reverse("flows.flow_create"), {"name": "Go Flow", "flow_type": Flow.TYPE_MESSAGE, "base_language": "eng"}
        )
        flow = Flow.objects.get(
            org=self.org, name="Go Flow", flow_type=Flow.TYPE_MESSAGE, version_number=Flow.CURRENT_SPEC_VERSION
        )

        # initial revision has no diff baseline so changes is null
        first = flow.revisions.order_by("id").last()
        self.assertIsNone(first.changes)

        # saving an unchanged definition is a no-op — returns the current revision and
        # doesn't create a new one
        same, _ = flow.save_revision(self.admin, dict(first.definition))
        self.assertEqual(first.id, same.id)
        self.assertEqual(1, flow.revisions.count())

        # renaming the flow shows up as a metadata tag in the next saved revision
        flow.name = "Renamed"
        flow.save(update_fields=("name",))
        rev2, _ = flow.save_revision(self.admin, dict(first.definition))
        self.assertEqual({"tags": ["metadata"]}, rev2.changes)

        # if migrating the prior revision blows up the save still succeeds with changes=None
        rev2.spec_version = "11.12"
        rev2.save(update_fields=("spec_version",))
        with patch(
            "temba.flows.models.FlowRevision.get_migrated_definition",
            side_effect=ValueError("boom"),
        ):
            rev3, _ = flow.save_revision(self.admin, dict(rev2.definition))
        self.assertIsNone(rev3.changes)

        # a trim failure shouldn't surface as a save failure — the inline trim is
        # best-effort housekeeping and the cron task is the safety net
        flow.name = "Trim Test"
        flow.save(update_fields=("name",))
        latest_def = flow.revisions.order_by("id").last().definition
        with patch(
            "temba.flows.models.FlowRevision.trim_for_flow",
            side_effect=RuntimeError("trim boom"),
        ):
            rev_after_trim_fail, _ = flow.save_revision(self.admin, dict(latest_def))
        self.assertIsNotNone(rev_after_trim_fail)
        self.assertTrue(FlowRevision.objects.filter(id=rev_after_trim_fail.id).exists())

        # definitions are saved at their own spec version, whether that's older or newer than ours
        for spec_version in ("14.3.0", "99.0.0"):
            flow.name = f"Spec {spec_version}"
            flow.save(update_fields=("name",))
            definition = flow.revisions.order_by("id").last().definition
            definition["spec_version"] = spec_version

            rev, _ = flow.save_revision(self.admin, definition)
            flow.refresh_from_db()
            self.assertEqual(spec_version, rev.spec_version)
            self.assertEqual(spec_version, rev.definition["spec_version"])
            self.assertEqual(spec_version, flow.version_number)

        # re-saving the same content at a newer spec version diffs against the prior migrated to that version
        prior = flow.revisions.order_by("id").last()
        definition = prior.definition
        definition["spec_version"] = "99.1.0"

        with patch.object(
            FlowRevision, "get_migrated_definition", autospec=True, side_effect=lambda r, to_version: dict(r.definition)
        ) as mock_migrate:
            rev, _ = flow.save_revision(self.admin, dict(definition))

        mock_migrate.assert_called_once_with(prior, to_version="99.1.0")
        self.assertEqual({"tags": ["spec"]}, rev.changes)

        # re-saving it at an older spec version than the prior doesn't try to migrate the prior down
        definition = rev.definition
        definition["spec_version"] = "99.0.0"

        with patch("temba.flows.models.FlowRevision.get_migrated_definition") as mock_migrate:
            rev, _ = flow.save_revision(self.admin, dict(definition))

        mock_migrate.assert_not_called()
        self.assertEqual({"tags": ["spec"]}, rev.changes)
        self.assertEqual("99.0.0", rev.spec_version)

        # can't save older spec version over newer
        definition = flow.revisions.order_by("id").last().definition
        definition["spec_version"] = Flow.FINAL_LEGACY_VERSION

        with self.assertRaises(FlowVersionConflictException):
            flow.save_revision(self.admin, definition)

        # can't save older revision over newer
        definition["spec_version"] = Flow.CURRENT_SPEC_VERSION
        definition["revision"] = 0

        with self.assertRaises(FlowUserConflictException):
            flow.save_revision(self.admin, definition)

    def test_clone(self):
        flow = self.create_flow("123456789012345678901234567890123456789012345678901234567890")  # 60 chars
        flow.expires_after_minutes = 60
        flow.save(update_fields=("expires_after_minutes",))

        copy1 = flow.clone(self.admin)

        self.assertNotEqual(flow.id, copy1.id)
        self.assertEqual(60, copy1.expires_after_minutes)

        # name should start with "Copy of" and be truncated to 64 chars
        self.assertEqual("Copy of 12345678901234567890123456789012345678901234567890123456", copy1.name)

        # cloning again should generate a unique name
        copy2 = flow.clone(self.admin)
        self.assertEqual("Copy of 123456789012345678901234567890123456789012345678901234 2", copy2.name)
        copy3 = flow.clone(self.admin)
        self.assertEqual("Copy of 123456789012345678901234567890123456789012345678901234 3", copy3.name)

        # ensure that truncating doesn't leave trailing spaces
        flow2 = self.create_flow("abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabc efghijkl")
        copy2 = flow2.clone(self.admin)
        self.assertEqual("Copy of abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabc", copy2.name)

    @cleanup(valkey=True)
    def test_get_run_counts(self):
        flow1 = self.create_flow("Test 1")
        flow2 = self.create_flow("Test 2")

        # a flushed status has its buffered amount added, and one only buffered in Valkey is still counted
        flow1.tallies.create(scope="status:C", count=3)
        flow1.tallies.create(scope="segment:a:b", count=7)
        flow2.tallies.create(scope="status:W", count=2)
        r = get_valkey_connection()
        r.hset(
            "{tallies}:live",
            mapping={f"F{flow1.id}|status:C": 1, f"F{flow1.id}|status:A": 2, f"F{flow2.id}|status:W": -2},
        )

        self.assertEqual({"C": 4, "A": 2}, flow1.get_run_counts())
        self.assertEqual({}, flow2.get_run_counts())
        self.assertEqual(0, flow1.get_run_counts()[FlowRun.STATUS_WAITING])

        flow1, flow2 = Flow.objects.filter(id__in=[flow1.id, flow2.id]).order_by("id")
        Flow.prefetch_run_counts([flow1, flow2])

        with self.assertNumQueries(0):
            self.assertEqual({"C": 4, "A": 2}, flow1.get_run_counts())
            self.assertEqual({}, flow2.get_run_counts())

    @cleanup(valkey=True)
    def test_get_activity(self):
        # node 1 exits to node 2 and nowhere, node 2 exits back to node 1
        nodes = [
            {
                "uuid": "01c175da-d23d-40a4-a845-c4a9bb4b481a",
                "actions": [],
                "exits": [
                    {
                        "uuid": "1fff74f4-c81f-4f4c-a03d-58d113c17da1",
                        "destination_uuid": "400d6b5e-c963-42a1-a06c-50bb9b1e38b1",
                    },
                    {"uuid": "6f607948-f3f0-4a6a-94b8-7fdd877895ca"},
                ],
            },
            {
                "uuid": "400d6b5e-c963-42a1-a06c-50bb9b1e38b1",
                "actions": [],
                "exits": [
                    {
                        "uuid": "a4fe3ada-b062-47e4-be58-bcbe1bca31b4",
                        "destination_uuid": "01c175da-d23d-40a4-a845-c4a9bb4b481a",
                    }
                ],
            },
        ]
        flow1 = self.create_flow("Test 1", nodes=nodes)
        flow2 = self.create_flow("Test 2")

        seg1 = FlowTally.segment_scope("1fff74f4-c81f-4f4c-a03d-58d113c17da1", "01c175da-d23d-40a4-a845-c4a9bb4b481a")
        seg2 = FlowTally.segment_scope("1fff74f4-c81f-4f4c-a03d-58d113c17da1", "400d6b5e-c963-42a1-a06c-50bb9b1e38b1")
        seg3 = FlowTally.segment_scope("a4fe3ada-b062-47e4-be58-bcbe1bca31b4", "01c175da-d23d-40a4-a845-c4a9bb4b481a")

        node1 = FlowTally.node_scope("01c175da-d23d-40a4-a845-c4a9bb4b481a")
        node2 = FlowTally.node_scope("400d6b5e-c963-42a1-a06c-50bb9b1e38b1")
        node3 = FlowTally.node_scope("8f6f5a26-1b6e-4d63-b7a1-8a3e2c1f0c11")

        # a node or segment no longer in the definition is ignored, a flushed one has its buffered amount added, and
        # one only buffered in Valkey is still counted
        flow1.tallies.create(scope=node1, count=3)
        flow1.tallies.create(scope=node3, count=2)
        flow1.tallies.create(scope=seg1, count=9)
        flow1.tallies.create(scope=seg2, count=3)
        r = get_valkey_connection()
        r.hset(
            "{tallies}:live",
            mapping={
                f"F{flow1.id}|{node1}": 1,
                f"F{flow1.id}|{node2}": 5,
                f"F{flow1.id}|{seg2}": 4,
                f"F{flow1.id}|{seg3}": 2,
            },
        )
        flow2.tallies.create(scope=node1, count=6)
        flow2.tallies.create(scope=seg3, count=6)

        self.assertEqual(
            (
                {"01c175da-d23d-40a4-a845-c4a9bb4b481a": 4, "400d6b5e-c963-42a1-a06c-50bb9b1e38b1": 5},
                {
                    "1fff74f4-c81f-4f4c-a03d-58d113c17da1:400d6b5e-c963-42a1-a06c-50bb9b1e38b1": 7,
                    "a4fe3ada-b062-47e4-be58-bcbe1bca31b4:01c175da-d23d-40a4-a845-c4a9bb4b481a": 2,
                },
            ),
            flow1.get_activity(),
        )

        # a segment whose total is buffered back to zero is omitted
        r.hset("{tallies}:live", f"F{flow1.id}|{seg3}", 0)
        self.assertEqual(
            {"1fff74f4-c81f-4f4c-a03d-58d113c17da1:400d6b5e-c963-42a1-a06c-50bb9b1e38b1": 7}, flow1.get_activity()[1]
        )

        # flow 2 has no segments in its definition
        self.assertEqual(({}, {}), flow2.get_activity())

        # nor does a flow with no revisions
        flow3 = Flow.create(self.org, self.admin, "No Revisions")
        self.assertEqual(({}, {}), flow3.get_activity())

    def test_get_category_counts(self):
        flow = self.create_flow("Favorites")
        flow.info = {
            "results": [
                {"key": "color", "name": "Color", "categories": ["Red", "Blue", "Green", "Other"]},
                {"key": "beer", "name": "Beer", "categories": ["Primus", "Mutzig", "Turbo King", "Skol", "Other"]},
                {"key": "name", "name": "Name", "categories": ["All Responses"]},
            ]
        }
        flow.save(update_fields=("info",))

        flow.result_counts.create(result="color", category="Blue", count=10)
        flow.result_counts.create(result="beer", category="Primus", count=10)
        flow.result_counts.create(result="name", category="All Responses", count=10)

        flow.result_counts.create(result="color", category="Red", count=5)
        flow.result_counts.create(result="beer", category="Primus", count=5)
        flow.result_counts.create(result="name", category="All Responses", count=5)

        flow.result_counts.create(result="color", category="Other", count=5)
        flow.result_counts.create(result="color", category="Other", count=-5)
        flow.result_counts.create(result="color", category="Green", count=5)
        flow.result_counts.create(result="beer", category="Skol", count=5)
        flow.result_counts.create(result="name", category="All Responses", count=5)

        # categories can be empty (e.g. set_run_result)
        flow.result_counts.create(result="color", category="", count=5)

        # name shouldn't be included since it's open ended
        self.assertEqual(
            [
                {
                    "key": "color",
                    "name": "Color",
                    "categories": [
                        {"name": "", "count": 5, "pct": 0.2},
                        {"name": "Blue", "count": 10, "pct": 0.4},
                        {"name": "Green", "count": 5, "pct": 0.2},
                        {"name": "Other", "count": 0, "pct": 0.0},
                        {"name": "Red", "count": 5, "pct": 0.2},
                    ],
                    "total": 25,
                },
                {
                    "key": "beer",
                    "name": "Beer",
                    "categories": [
                        {"name": "Primus", "count": 15, "pct": 0.75},
                        {"name": "Skol", "count": 5, "pct": 0.25},
                    ],
                    "total": 20,
                },
            ],
            flow.get_category_counts(),
        )

        # check no change after squashing except zero count for Other gone
        squash_flow_counts()

        self.assertEqual(
            [
                {
                    "key": "color",
                    "name": "Color",
                    "categories": [
                        {"name": "", "count": 5, "pct": 0.2},
                        {"name": "Blue", "count": 10, "pct": 0.4},
                        {"name": "Green", "count": 5, "pct": 0.2},
                        {"name": "Red", "count": 5, "pct": 0.2},
                    ],
                    "total": 25,
                },
                {
                    "key": "beer",
                    "name": "Beer",
                    "categories": [
                        {"name": "Primus", "count": 15, "pct": 0.75},
                        {"name": "Skol", "count": 5, "pct": 0.25},
                    ],
                    "total": 20,
                },
            ],
            flow.get_category_counts(),
        )

    def test_start_counts(self):
        # create start for 10 contacts
        flow = self.create_flow("Test")
        start = FlowStart.objects.create(org=self.org, flow=flow, created_by=self.admin)
        for i in range(10):
            start.contacts.add(self.create_contact("Bob", urns=[f"twitter:bobby{i}"]))

        # create runs for first 5
        for c in start.contacts.order_by("id")[:5]:
            MockSessionWriter(contact=c, flow=flow, start=start).wait().save()

        # check our count
        self.assertEqual(FlowStartCount.get_count(start), 5)

        # create runs for last 5
        for c in start.contacts.order_by("id")[5:]:
            MockSessionWriter(contact=c, flow=flow, start=start).wait().save()

        # check our count
        self.assertEqual(FlowStartCount.get_count(start), 10)

        # squash them
        FlowStartCount.squash()
        self.assertEqual(FlowStartCount.get_count(start), 10)

    def test_flow_keyword_update(self):
        self.login(self.admin)
        flow = Flow.create(self.org, self.admin, "Flow")
        flow.flow_type = Flow.TYPE_SURVEY
        flow.save(update_fields=("flow_type",))

        # keywords aren't an option for survey flows
        response = self.client.get(reverse("flows.flow_update", args=[flow.uuid]))
        self.assertNotIn("keyword_triggers", response.context["form"].fields)
        self.assertNotIn("ignore_triggers", response.context["form"].fields)

        # send update with triggers and ignore flag anyways
        post_data = dict()
        post_data["name"] = "Flow With Keyword Triggers"
        post_data["keyword_triggers"] = "notallowed"
        post_data["ignore_keywords"] = True
        post_data["expires_after_minutes"] = 60 * 12
        response = self.client.post(reverse("flows.flow_update", args=[flow.uuid]), post_data, follow=True)

        # still shouldn't have any triggers
        flow.refresh_from_db()
        self.assertFalse(flow.ignore_triggers)
        self.assertEqual(0, flow.triggers.all().count())

    def test_importing_dependencies(self):
        # create channel to be matched by name
        channel = self.create_channel("TG", "RapidPro Test", "12345324635")

        flow = self.get_flow("dependencies_v13")
        flow_def = flow.get_definition()

        # global should have been created with blank value
        self.assertTrue(self.org.globals.filter(name="Org Name", key="org_name", value="").exists())

        # topic should have been created too
        self.assertTrue(self.org.topics.filter(name="Support").exists())

        # fields created with type if exists in export
        self.assertTrue(self.org.fields.filter(key="cat_breed", name="Cat Breed", value_type="T").exists())
        self.assertTrue(self.org.fields.filter(key="french_age", value_type="N").exists())

        # reference to channel changed to match existing channel by name
        self.assertEqual(
            {"uuid": str(channel.uuid), "name": "RapidPro Test"}, flow_def["nodes"][0]["actions"][4]["channel"]
        )

    def test_flow_info(self):
        # test importing both old and new flow formats
        for flow_file in ("favorites", "favorites_v13"):
            flow = self.get_flow(flow_file)

            self.assertEqual(
                flow.info["results"],
                [
                    {
                        "key": "color",
                        "name": "Color",
                        "categories": ["Red", "Green", "Blue", "Cyan", "Other"],
                        "node_uuids": [matchers.UUIDString(version=4)],
                    },
                    {
                        "key": "beer",
                        "name": "Beer",
                        "categories": ["Mutzig", "Primus", "Turbo King", "Skol", "Other"],
                        "node_uuids": [matchers.UUIDString(version=4)],
                    },
                    {
                        "key": "name",
                        "name": "Name",
                        "categories": ["All Responses"],
                        "node_uuids": [matchers.UUIDString(version=4)],
                    },
                ],
            )
            self.assertEqual(len(flow.info["parent_refs"]), 0)

    def test_group_send(self):
        # create an inactive group with the same name, to test that this doesn't blow up our import
        group = ContactGroup.get_or_create(self.org, self.admin, "Survey Audience")
        group.soft_delete(self.admin)

        # and create another as well
        ContactGroup.get_or_create(self.org, self.admin, "Survey Audience")

        # fetching a flow with a group send shouldn't throw
        self.get_flow("group_send_flow")

    def test_delete(self):
        flow = self.get_flow("favorites_v13")
        flow_nodes = flow.get_definition()["nodes"]
        color_prompt = flow_nodes[0]
        color_split = flow_nodes[2]
        beer_prompt = flow_nodes[3]
        beer_split = flow_nodes[5]

        # create a campaign that contains this flow
        friends = self.create_group("Friends", [])
        poll_date = self.create_field("poll_date", "Poll Date", value_type=ContactField.TYPE_DATETIME)

        campaign = Campaign.create(self.org, self.admin, Campaign.get_unique_name(self.org, "Favorite Poll"), friends)
        event1 = CampaignEvent.create_flow_event(
            self.org, self.admin, campaign, poll_date, offset=0, unit="D", flow=flow, delivery_hour="13"
        )

        # create a trigger that contains this flow
        trigger = Trigger.create(
            self.org, self.admin, Trigger.TYPE_KEYWORD, flow, keywords=["poll"], match_type=Trigger.MATCH_FIRST_WORD
        )

        # run the flow
        (
            MockSessionWriter(self.contact, flow)
            .visit(color_prompt)
            .visit(color_split)
            .wait()
            .resume(msg=self.create_incoming_msg(self.contact, "RED"))
            .visit(beer_prompt)
            .visit(beer_split)
            .wait()
            .save()
        )

        # run it again to completion
        joe = self.create_contact("Joe", phone="1234")
        (
            MockSessionWriter(joe, flow)
            .visit(color_prompt)
            .visit(color_split)
            .wait()
            .resume(msg=self.create_incoming_msg(joe, "green"))
            .visit(beer_prompt)
            .visit(beer_split)
            .wait()
            .resume(msg=self.create_incoming_msg(joe, "primus"))
            .complete()
            .save()
        )

        # try to remove the flow, not logged in, no dice
        response = self.client.post(reverse("flows.flow_delete", args=[flow.uuid]))
        self.assertLoginRedirect(response)

        # login as admin
        self.login(self.admin)
        response = self.client.post(reverse("flows.flow_delete", args=[flow.uuid]))
        self.assertEqual(200, response.status_code)

        # flow should no longer be active
        flow.refresh_from_db()
        self.assertIsNotNone(flow.deleted_on)

        # runs should not be deleted
        self.assertEqual(flow.runs.count(), 2)

        # our campaign event and trigger should no longer be active
        event1.refresh_from_db()
        self.assertIsNotNone(event1.deleted_on)

        trigger.refresh_from_db()
        self.assertIsNotNone(trigger.deleted_on)
