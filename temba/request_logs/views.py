from smartmin.views import SmartCRUDL, SmartReadView

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from temba.orgs.views.base import BaseListView
from temba.orgs.views.mixins import OrgObjPermsMixin
from temba.utils import str_to_bool
from temba.utils.views.mixins import ContextMenuMixin, SpaMixin

from .models import HTTPLog


class HTTPLogCRUDL(SmartCRUDL):
    model = HTTPLog
    actions = ("webhooks", "read")

    class Webhooks(SpaMixin, ContextMenuMixin, BaseListView):
        default_order = ("-created_on",)
        select_related = ("flow",)
        fields = ("flow", "url", "status_code", "request_time", "created_on")
        menu_path = "/flow/history/webhooks"

        def derive_title(self):
            if str_to_bool(self.request.GET.get("error")):
                return _("Failed Webhooks")
            return _("Webhooks")

        def derive_queryset(self, **kwargs):
            qs = super().derive_queryset(**kwargs).filter(flow__isnull=False)
            if str_to_bool(self.request.GET.get("error")):
                qs = qs.filter(is_error=True)
            return qs

        def build_context_menu(self, menu):
            if str_to_bool(self.request.GET.get("error")):
                menu.add_link(_("All logs"), reverse("request_logs.httplog_webhooks"))
            else:
                menu.add_link(_("Errors"), f"{reverse('request_logs.httplog_webhooks')}?error=1")

    class Read(SpaMixin, OrgObjPermsMixin, SmartReadView):
        fields = ("description", "created_on")

        permission = "request_logs.httplog_webhooks"
        menu_path = "/flow/history/webhooks"
