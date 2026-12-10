from datetime import timedelta
from unittest.mock import patch
from uuid import UUID

from django.urls import reverse
from django.utils import timezone

from temba.flows.models import WebhookLog
from temba.tests import CRUDLTestMixin, TembaTest
from temba.utils.uuid import uuid7
from temba.utils.views.mixins import TEMBA_MENU_SELECTION


class WebhookLogTest(TembaTest):
    def test_get(self):
        flow = self.create_flow("Test")
        uuid1 = self.create_webhook_log(flow, "http://org1.bar/1", 200, created_on=timezone.now() - timedelta(days=3))
        uuid2 = self.create_webhook_log(flow, "http://org1.bar/2", 200, created_on=timezone.now() - timedelta(days=2))
        uuid3 = self.create_webhook_log(flow, "http://org1.bar/3", 503, created_on=timezone.now() - timedelta(days=1))
        uuid4 = self.create_webhook_log(flow, "http://org1.bar/4", 200)
        self.create_webhook_log(flow, "http://org2.bar/", 200, org=self.org2)

        # other workspace logs can't be fetched
        self.assertIsNone(WebhookLog.get_by_uuid(self.org2, UUID(uuid2)))

        log = WebhookLog.get_by_uuid(self.org, UUID(uuid3))
        self.assertEqual(UUID(uuid3), log.uuid)
        self.assertEqual(flow, log.flow)
        self.assertEqual("http://org1.bar/3", log.url)
        self.assertEqual(503, log.status_code)
        self.assertTrue(log.is_error)
        self.assertEqual(12, log.elapsed_ms)
        self.assertEqual("http://org1.bar/3", log.get_display()["url"])
        self.assertEqual("HTTP/1.1 503\r\n\r\n", log.get_display()["response"])

        # page through them, newest first
        logs, prev_after, next_after = WebhookLog.get_by_org(self.org, limit=2)
        self.assertEqual([UUID(uuid4), UUID(uuid3)], [l.uuid for l in logs])
        self.assertEqual([flow, flow], [l.flow for l in logs])
        self.assertIsNone(prev_after)
        self.assertEqual(UUID(uuid3), next_after)

        logs, prev_after, next_after = WebhookLog.get_by_org(self.org, limit=2, after_uuid=next_after)
        self.assertEqual([UUID(uuid2), UUID(uuid1)], [l.uuid for l in logs])
        self.assertIsNone(next_after)


class WebhookCRUDLTest(TembaTest, CRUDLTestMixin):
    def test_webhooks(self):
        flow = self.create_flow("Test")
        uuid1 = self.create_webhook_log(flow, "http://org1.bar/ok", 200, created_on=timezone.now() - timedelta(hours=1))
        uuid2 = self.create_webhook_log(flow, "http://org1.bar/fail", 400)
        self.create_webhook_log(flow, "http://org2.bar/", 200, org=self.org2)

        webhooks_url = reverse("flows.flow_webhooks")
        log_url = reverse("flows.flow_webhook", args=[uuid1])
        error_log_url = reverse("flows.flow_webhook", args=[uuid2])

        self.assertRequestDisallowed(webhooks_url, [None, self.operator])
        response = self.requestView(webhooks_url, self.editor)
        self.assertEqual(200, response.status_code)
        self.assertEqual([UUID(uuid2), UUID(uuid1)], [l.uuid for l in response.context["object_list"]])
        self.assertContains(response, "Webhooks")
        self.assertContains(response, log_url)
        self.assertContains(response, error_log_url)
        self.assertNotContains(response, "org2.bar")
        self.assertEqual("/flow/history/webhooks", response.headers.get(TEMBA_MENU_SELECTION))

        with patch("temba.flows.views.FlowCRUDL.Webhooks.page_size", 1):
            response = self.requestView(webhooks_url, self.admin)
            self.assertEqual([UUID(uuid2)], [l.uuid for l in response.context["object_list"]])
            self.assertContains(response, f"?after={uuid2}")

            response = self.requestView(f"{webhooks_url}?after={uuid2}", self.admin)
            self.assertEqual([UUID(uuid1)], [l.uuid for l in response.context["object_list"]])
            self.assertEqual(
                {"has_previous": True, "previous_page_after": "", "has_next": False, "next_page_after": None},
                response.context["page_obj"],
            )

        self.assertEqual(404, self.requestView(f"{webhooks_url}?after=xyz", self.admin).status_code)

        # view the individual log item
        self.assertRequestDisallowed(log_url, [None, self.operator, self.admin2])
        response = self.requestView(log_url, self.editor)
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "200")
        self.assertContains(response, "org1.bar/ok")
        self.assertContains(response, "Test")
        self.assertEqual("/flow/history/webhooks", response.headers.get(TEMBA_MENU_SELECTION))

        # malformed UUID
        self.assertEqual(
            404, self.requestView("/flow/webhooks/------------------------------------/", self.editor).status_code
        )

        # unknown log
        response = self.requestView(reverse("flows.flow_webhook", args=[uuid7()]), self.editor)
        self.assertEqual(404, response.status_code)
