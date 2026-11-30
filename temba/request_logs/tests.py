from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from temba.tests import CRUDLTestMixin, TembaTest
from temba.utils.views.mixins import TEMBA_MENU_SELECTION

from .models import HTTPLog
from .tasks import trim_http_logs


class HTTPLogTest(TembaTest):
    def test_trim_logs_task(self):
        HTTPLog.objects.create(
            url="http://org1.bar/zap/?text=" + ("0123456789" * 30),
            request="GET /zap",
            response=" OK 200",
            is_error=False,
            log_type=HTTPLog.WEBHOOK_CALLED,
            request_time=10,
            org=self.org,
            created_on=timezone.now() - timedelta(days=7),
        )
        l2 = HTTPLog.objects.create(
            url="http://org2.bar/zap",
            request="GET /zap",
            response=" OK 200",
            is_error=False,
            log_type=HTTPLog.WEBHOOK_CALLED,
            request_time=10,
            org=self.org,
        )

        trim_http_logs()

        # should only have one log remaining and should be l2
        self.assertEqual(1, HTTPLog.objects.all().count())
        self.assertTrue(HTTPLog.objects.filter(id=l2.id))


class HTTPLogCRUDLTest(TembaTest, CRUDLTestMixin):
    def test_webhooks(self):
        flow = self.create_flow("Test")
        l1 = HTTPLog.objects.create(
            org=self.org,
            log_type="webhook_called",
            url="http://org1.bar/",
            request="GET /zap\nHost: org1.bar\n\n",
            response=" OK 200",
            request_time=10,
            is_error=False,
            flow=flow,
        )

        # log with error
        l2 = HTTPLog.objects.create(
            org=self.org,
            log_type="webhook_called",
            url="http://org1.bar/",
            request="GET /zap\nHost: org1.bar\n\n",
            response=" ERROR 400",
            request_time=10,
            is_error=True,
            flow=flow,
        )

        # log from other org
        HTTPLog.objects.create(
            org=self.org2,
            log_type="webhook_called",
            url="http://org1.bar/",
            request="GET /zap\nHost: org1.bar\n\n",
            response=" OK 200",
            request_time=10,
            is_error=False,
            flow=flow,
        )

        # non-webhook log
        HTTPLog.objects.create(
            org=self.org,
            log_type="intents_synced",
            url="http://org1.bar/",
            request="GET /zap\nHost: org1.bar\n\n",
            response=" OK 200",
            request_time=10,
            is_error=False,
        )

        webhooks_url = reverse("request_logs.httplog_webhooks")
        log_url = reverse("request_logs.httplog_read", args=[l1.id])
        error_log_url = reverse("request_logs.httplog_read", args=[l2.id])

        self.assertRequestDisallowed(webhooks_url, [None, self.agent])
        response = self.assertListFetch(webhooks_url, [self.editor, self.admin], context_objects=[l2, l1])
        self.assertContains(response, "Webhooks")
        self.assertContains(response, log_url)
        self.assertContains(response, error_log_url)
        self.assertContentMenu(webhooks_url, self.admin, ["Errors"])

        response = self.assertListFetch(webhooks_url + "?error=1", [self.editor, self.admin], context_objects=[l2])
        self.assertContains(response, "Failed Webhooks")
        self.assertNotContains(response, log_url)
        self.assertContains(response, error_log_url)
        self.assertContentMenu(webhooks_url + "?error=1", self.admin, ["All logs"])

        # view the individual log item
        self.assertRequestDisallowed(log_url, [None, self.agent, self.admin2])
        response = self.assertReadFetch(log_url, [self.editor, self.admin], context_object=l1)
        self.assertContains(response, "200")
        self.assertContains(response, "org1.bar")

        response = self.assertReadFetch(log_url, [self.editor], context_object=l1)
        self.assertEqual("/flow/history/webhooks", response.headers.get(TEMBA_MENU_SELECTION))
