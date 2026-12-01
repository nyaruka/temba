from uuid import UUID

from smartmin.views import SmartCRUDL, SmartTemplateView

from django.http import Http404
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from temba.orgs.views.mixins import OrgPermsMixin
from temba.utils.views.mixins import SpaMixin

from .models import HTTPLog, WebhookLog


class HTTPLogCRUDL(SmartCRUDL):
    model = HTTPLog
    actions = ("webhooks", "read")

    class Webhooks(SpaMixin, OrgPermsMixin, SmartTemplateView):
        """
        The workspace's webhook calls, newest first, paged by the UUID of the last call on a page
        """

        permission = "request_logs.httplog_webhooks"
        title = _("Webhooks")
        menu_path = "/flow/history/webhooks"
        page_size = 50

        def get_context_data(self, **kwargs):
            try:
                after = UUID(self.request.GET["after"]) if self.request.GET.get("after") else None
            except ValueError:
                raise Http404()

            logs, prev_after, next_after = WebhookLog.get_by_org(
                self.request.org, limit=self.page_size, after_uuid=after
            )

            context = super().get_context_data(**kwargs)
            context["object_list"] = logs
            context["page_obj"] = {
                # the first page has no `after`, so a previous page without one is still a page to go back to
                "has_previous": bool(after),
                "previous_page_after": prev_after or "",
                "has_next": bool(next_after),
                "next_page_after": next_after,
            }
            return context

    class Read(SpaMixin, OrgPermsMixin, SmartTemplateView):
        permission = "request_logs.httplog_webhooks"
        title = _("Webhook Call")
        menu_path = "/flow/history/webhooks"

        @classmethod
        def derive_url_pattern(cls, path, action):
            return r"^%s/%s/(?P<uuid>[0-9a-f-]{36})/$" % (path, action)

        @cached_property
        def log(self) -> WebhookLog:
            log = WebhookLog.get_by_uuid(self.request.org, UUID(self.kwargs["uuid"]))
            if not log:
                raise Http404()
            return log

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["object"] = self.log
            context["display"] = self.log.get_display()
            return context
