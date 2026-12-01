import logging
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import iso8601

from django.conf import settings
from django.db import models
from django.db.models import Index, Q
from django.utils import timezone

from temba.channels.models import Channel
from temba.flows.models import Flow
from temba.orgs.models import Org
from temba.utils import dynamo

logger = logging.getLogger(__name__)


class HTTPLog(models.Model):
    """
    HTTPLog is used to log HTTP requests and responses.
    """

    HEALTHY_TIME_LIMIT = 10_000  # a call that takes longer than 10 seconds is considered unhealthy

    # log type choices
    WEBHOOK_CALLED = "webhook_called"

    # possible log type choices and descriptive names
    LOG_TYPE_CHOICES = ((WEBHOOK_CALLED, "Webhook Called"),)

    org = models.ForeignKey(Org, related_name="http_logs", on_delete=models.PROTECT)
    log_type = models.CharField(max_length=32, choices=LOG_TYPE_CHOICES)

    url = models.URLField(max_length=2048)
    status_code = models.IntegerField(default=0, null=True)
    request = models.TextField()
    response = models.TextField(null=True)
    request_time = models.IntegerField()  # how long this request took in milliseconds
    num_retries = models.IntegerField(default=0, null=True)
    created_on = models.DateTimeField(default=timezone.now)

    # whether this was an error which is dependent on the service being called
    is_error = models.BooleanField()

    # foreign keys for fetching logs
    flow = models.ForeignKey(Flow, related_name="http_logs", on_delete=models.PROTECT, null=True)
    channel = models.ForeignKey(Channel, related_name="http_logs", on_delete=models.PROTECT, null=True)

    def get_display(self) -> dict:
        return {
            "url": self.url,
            "status_code": self.status_code,
            "request": self.request,
            "response": self.response or "",
            "elapsed_ms": self.request_time,
            "retries": self.num_retries,
            "created_on": self.created_on.isoformat(),
        }

    class Meta:
        indexes = (
            # for webhook log view
            Index(name="httplog_org_flows_only", fields=("org", "-created_on"), condition=Q(flow__isnull=False)),
            # for webhook log view errors only
            Index(
                name="httplog_org_flows_only_error",
                fields=("org", "-created_on"),
                condition=Q(flow__isnull=False, is_error=True),
            ),
        )


@dataclass
class WebhookLog:
    """
    A log of a webhook call made by a flow, written by mailroom to DynamoDB
    """

    uuid: UUID
    org: Org
    flow_uuid: UUID
    url: str
    status_code: int
    is_error: bool
    elapsed_ms: int
    created_on: datetime
    data_gz: bytes = field(repr=False)
    flow: Flow | None = None

    @classmethod
    def get_retention_cutoff(cls) -> datetime:
        """
        Gets the time before which logs are expired, even if DynamoDB hasn't got round to deleting them yet
        """
        return timezone.now() - settings.RETENTION_PERIODS["webhooklog"]

    @classmethod
    def get_by_uuid(cls, org, uuid: UUID):
        """
        Gets the given log of the given workspace, with its flow loaded, or None if there's no such log
        """
        items = dynamo.batch_get(dynamo.MAIN, [cls._get_key(org, uuid)])
        logs = [cls._from_item(org, i) for i in items if i["OrgID"] == org.id]
        logs = [l for l in logs if l.created_on > cls.get_retention_cutoff()]

        cls._prefetch_flows(org, logs)
        return logs[0] if logs else None

    @classmethod
    def get_by_org(cls, org, *, limit=50, after_uuid=None) -> tuple[list, UUID | None, UUID | None]:
        """
        Gets a page of the given workspace's logs, newest first, with their flows loaded. Returns the page and the
        after UUIDs for the previous and next pages.
        """
        pks = [f"org#{org.uuid}#whk#{b}" for b in "0123456789abcdef"]
        after_sk = f"log#{after_uuid}" if after_uuid else None
        items, prev_after_sk, next_after_sk = dynamo.merged_page_query(
            dynamo.MAIN, pks, desc=True, limit=limit, after_sk=after_sk
        )

        cutoff = cls.get_retention_cutoff()
        logs = [cls._from_item(org, i) for i in items if i["OrgID"] == org.id]
        unexpired = [l for l in logs if l.created_on > cutoff]

        # logs are ordered by time so once we hit an expired one, there's nothing more to page to
        if len(unexpired) < len(logs):
            next_after_sk = None

        cls._prefetch_flows(org, unexpired)

        def sk_to_uuid(sk):
            return UUID(sk.split("#")[1]) if sk else None

        return unexpired, sk_to_uuid(prev_after_sk), sk_to_uuid(next_after_sk)

    @staticmethod
    def _get_key(org, uuid) -> tuple[str, str]:
        return f"org#{org.uuid}#whk#{str(uuid)[-1]}", f"log#{uuid}"

    @classmethod
    def _from_item(cls, org, item: dict):
        assert item["OrgID"] == org.id, "org ID mismatch for webhook log"

        data = item["Data"]

        return cls(
            uuid=UUID(item["SK"].split("#")[1]),
            org=org,
            flow_uuid=UUID(data["flow_uuid"]),
            url=data["url"],
            status_code=int(data["status_code"]),
            is_error=data["is_error"],
            elapsed_ms=int(data["elapsed_ms"]),
            created_on=iso8601.parse_date(data["created_on"]),
            data_gz=item["DataGZ"],
        )

    @staticmethod
    def _prefetch_flows(org, logs: list):
        flows = Flow.objects.filter(org=org, uuid__in={l.flow_uuid for l in logs}).only("uuid", "name")
        by_uuid = {f.uuid: f for f in flows}
        for log in logs:
            log.flow = by_uuid.get(log.flow_uuid)

    def get_display(self) -> dict:
        """
        Gets the call's request and response for display, which are only decompressed for a single log
        """
        http_log = dynamo.load_jsongz(self.data_gz)["http_logs"][0]

        return {
            "url": http_log["url"],
            "status_code": http_log.get("status_code", 0),
            "request": http_log["request"],
            "response": http_log.get("response", ""),
            "elapsed_ms": http_log["elapsed_ms"],
            "retries": http_log.get("retries", 0),
            "created_on": http_log["created_on"],
        }
