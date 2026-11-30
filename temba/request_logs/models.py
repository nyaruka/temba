import logging

from django.db import models
from django.db.models import Index, Q
from django.utils import timezone

from temba.channels.models import Channel
from temba.flows.models import Flow
from temba.orgs.models import Org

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
