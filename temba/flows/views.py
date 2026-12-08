import logging
from datetime import datetime, timedelta
from uuid import UUID

import regex
from django_valkey import get_valkey_connection
from packaging.version import InvalidVersion, Version
from smartmin.views import (
    SmartCreateView,
    SmartCRUDL,
    SmartDeleteView,
    SmartFormView,
    SmartTemplateView,
    SmartUpdateView,
)

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models.functions import Lower
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.encoding import force_str
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt

from temba import mailroom
from temba.campaigns.models import CampaignEvent
from temba.channels.models import Channel
from temba.contacts.models import URN
from temba.flows.models import Flow, FlowStart
from temba.ivr.models import Call
from temba.mailroom.client.types import Exclusions
from temba.orgs.models import IntegrationType, Org
from temba.orgs.views.base import (
    BaseDependencyDeleteModal,
    BaseExportModal,
    BaseListComponentView,
    BaseListView,
    BaseMenuView,
    BaseReadView,
    BaseUpdateModal,
    LimitAwareMixin,
)
from temba.orgs.views.mixins import OrgObjPermsMixin, OrgPermsMixin, UniqueNameMixin
from temba.triggers.models import Trigger
from temba.utils import json, languages
from temba.utils.fields import (
    CheckboxWidget,
    ContactSearchWidget,
    InputWidget,
    SelectMultipleWidget,
    SelectWidget,
    TembaChoiceField,
)
from temba.utils.uuid import UUID_REGEX, is_uuid
from temba.utils.views.mixins import ContextMenuMixin, ModalFormMixin, ScopedUpdateMixin, SpaMixin

from .models import (
    FlowLabel,
    FlowRun,
    FlowStartCount,
    FlowUserConflictException,
    FlowVersionConflictException,
    ResultsExport,
    WebhookLog,
)

logger = logging.getLogger(__name__)


class BaseFlowForm(UniqueNameMixin, forms.ModelForm):
    def __init__(self, org, branding, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.org = org
        self.branding = branding

    def clean_keyword_triggers(self):
        value = self.data.getlist("keyword_triggers", [])

        duplicates = []
        wrong_format = []
        cleaned_keywords = []

        for keyword in value:
            keyword = keyword.lower().strip()
            if not keyword:  # pragma: needs cover
                continue

            if (
                not regex.match(r"^\w+$", keyword, flags=regex.UNICODE | regex.V0)
                or len(keyword) > Trigger.KEYWORD_MAX_LEN
            ):
                wrong_format.append(keyword)

            # make sure it won't conflict with existing triggers
            conflicts = Trigger.get_conflicts(self.org, Trigger.TYPE_KEYWORD, keywords=[keyword])
            if self.instance.pk:
                own_conflicts = conflicts.filter(flow=self.instance.id)
                if own_conflicts.filter(match_type=Trigger.MATCH_PHRASE).exists():
                    raise forms.ValidationError(_('"%s" is already used by a phrase trigger for this flow.') % keyword)
                conflicts = conflicts.exclude(flow=self.instance.id)

            if conflicts:
                duplicates.append(keyword)
            else:
                cleaned_keywords.append(keyword)

        if wrong_format:
            raise forms.ValidationError(
                _("Must be single words, less than %(limit)d characters, containing only letters and numbers.")
                % {"limit": Trigger.KEYWORD_MAX_LEN}
            )

        if duplicates:
            joined = ", ".join([f'"{k}"' for k in duplicates])
            if len(duplicates) > 1:
                error_message = _("%(keywords)s are already used for another flow.") % {"keywords": joined}
            else:
                error_message = _("%(keyword)s is already used for another flow.") % {"keyword": joined}
            raise forms.ValidationError(error_message)

        return cleaned_keywords

    class Meta:
        model = Flow
        fields = "__all__"


class FlowCRUDL(SmartCRUDL):
    model = Flow
    actions = (
        "list",
        "archived",
        "copy",
        "create",
        "delete",
        "update",
        "menu",
        "simulate",
        "change_language",
        "export_results",
        "editor",
        "results",
        "result_chart",
        "preview_start",
        "start",
        "interrupt",
        "activity",
        "engagement_timeline",
        "engagement_progress",
        "engagement_dow",
        "engagement_hod",
        "filter",
        "revisions",
        "recent_contacts",
        "assets",
        "webhooks",
        "webhook",
    )

    class Menu(BaseMenuView):
        @classmethod
        def derive_url_pattern(cls, path, action):
            return r"^%s/%s/((?P<submenu>[A-z]+)/)?$" % (path, action)

        def derive_menu(self):
            labels = FlowLabel.objects.filter(org=self.request.org).order_by(Lower("name"))

            menu = []
            menu.append(self.create_menu_item(menu_id="", name=_("Active"), icon="active", href="flows.flow_list"))
            menu.append(
                self.create_menu_item(
                    name=_("Archived"),
                    icon="archive",
                    href="flows.flow_archived",
                    perm="flows.flow_list",
                )
            )

            if self.has_org_perm("globals.global_list"):
                menu.append(self.create_divider())
                menu.append(self.create_menu_item(name=_("Globals"), icon="global", href="globals.global_list"))

            label_items = []
            for label in labels:
                label_items.append(
                    self.create_menu_item(
                        icon="label",
                        menu_id=label.uuid,
                        name=label.name,
                        href=reverse("flows.flow_filter", args=[label.uuid]),
                        perm="flows.flow_list",
                        count=label.get_flow_count(),
                    )
                )

            history_items = []
            if self.has_org_perm("flows.flowstart_list"):
                history_items.append(
                    self.create_menu_item(menu_id="starts", name=_("Starts"), href=reverse("flows.flowstart_list"))
                )
            if self.has_org_perm("flows.flow_webhooks"):
                history_items.append(
                    self.create_menu_item(menu_id="webhooks", name=_("Webhooks"), href=reverse("flows.flow_webhooks"))
                )

            if history_items:
                menu.append(self.create_menu_item(name=_("History"), items=history_items, inline=True))

            if label_items:
                menu.append(self.create_menu_item(name=_("Labels"), items=label_items, inline=True))

            return menu

    class RecentContacts(BaseReadView):
        """
        Used by the editor for the rollover of recent contacts coming out of a split
        """

        permission = "flows.flow_editor"

        @classmethod
        def derive_url_pattern(cls, path, action):
            return rf"^{path}/{action}/(?P<uuid>[0-9a-f-]+)/(?P<exit_uuid>[0-9a-f-]+)/(?P<dest_uuid>[0-9a-f-]+)/$"

        def render_to_response(self, context, **response_kwargs):
            exit_uuid, dest_uuid = self.kwargs["exit_uuid"], self.kwargs["dest_uuid"]

            return JsonResponse(self.object.get_recent_contacts(exit_uuid, dest_uuid), safe=False)

    class Revisions(BaseReadView):
        """
        Used by the editor for fetching and saving flow definitions
        """

        permission = "flows.flow_editor"

        UPGRADED_ERROR = _(
            "Your flow has been upgraded to the latest version. "
            "In order to continue editing, please refresh your browser."
        )

        @classmethod
        def derive_url_pattern(cls, path, action):
            return r"^%s/%s/(?P<uuid>[0-9a-f-]+)/((?P<revision_id>\d+|latest)/)?$" % (path, action)

        def get(self, request, *args, **kwargs):
            flow = self.get_object()
            revision_id = self.kwargs.get("revision_id")

            # the editor requests the spec version of the server which served it, which may differ from ours
            # during a deploy or if the editor was loaded before an upgrade
            try:
                requested_version = Version(request.GET.get("version", Flow.CURRENT_SPEC_VERSION))
            except InvalidVersion:
                return JsonResponse({"error": "invalid version"}, status=400)

            # we are looking for a specific revision, fetch it and migrate it forward
            if revision_id:
                if revision_id == "latest":
                    revision = flow.revisions.all().order_by("-revision").first()
                else:
                    revision = get_object_or_404(flow.revisions.filter(id=revision_id))

                # migrations only go forward, so an editor that predates the revision's minor version (e.g. one
                # loaded before an upgrade) can't be given something it understands and needs reloading
                if Version(revision.spec_version).release[:2] > requested_version.release[:2]:
                    return JsonResponse({"error": self.UPGRADED_ERROR}, status=409)

                definition = revision.get_migrated_definition(to_version=str(requested_version))

                # inspect to get up to date info about the flow
                info = mailroom.get_client().flow_inspect(flow.org, definition)
                return JsonResponse(
                    {
                        "definition": definition,
                        "info": info,
                        "issues": info["issues"],  # deprecated
                        "metadata": info,  # deprecated
                    }
                )

            # orderwise return summaries of the latest 100
            return JsonResponse(
                {"results": [rev.as_json() for rev in flow.revisions.all().order_by("-revision")[:100]]}
            )

        def post(self, request, *args, **kwargs):
            try:
                definition = json.loads(force_str(request.body))
                Version(definition[Flow.DEFINITION_SPEC_VERSION])
            except ValueError, TypeError, KeyError:  # InvalidVersion is a ValueError
                return JsonResponse(
                    {
                        "status": "failure",
                        "description": _("Your flow failed validation. Please refresh your browser."),
                        "detail": None,
                    },
                    status=400,
                )

            try:
                flow = self.get_object(self.get_queryset())
                revision, issues = flow.save_revision(self.request.user, definition)
                return JsonResponse(
                    {
                        "status": "success",
                        "saved_on": json.encode_datetime(flow.saved_on, micros=True),
                        "revision": revision.as_json(),
                        "info": flow.info,
                        "issues": issues,  # deprecated
                        "metadata": flow.info,  # deprecated
                    }
                )

            except mailroom.FlowValidationException as e:
                error = _("Your flow failed validation. Please refresh your browser.")
                detail = str(e)
            except FlowVersionConflictException:
                error = self.UPGRADED_ERROR
                detail = None
            except FlowUserConflictException as e:
                error = (
                    _(
                        "%s is currently editing this Flow. "
                        "Your changes will not be saved until you refresh your browser."
                    )
                    % e.other_user
                )
                detail = None
            except Exception:  # pragma: no cover
                logger.exception("Error saving flow revision")
                error = _("Your flow could not be saved. Please refresh your browser.")
                detail = None

            return JsonResponse({"status": "failure", "description": error, "detail": detail}, status=400)

    class Create(ModalFormMixin, LimitAwareMixin, OrgPermsMixin, SmartCreateView):
        class Form(BaseFlowForm):
            keyword_triggers = forms.CharField(
                required=False,
                label=_("Keyword triggers"),
                help_text=_("Contacts who send any of these keywords will start this flow."),
                widget=SelectWidget(
                    attrs={
                        "widget_only": False,
                        "multi": True,
                        "searchable": True,
                        "tags": True,
                        "space_select": True,
                        "placeholder": _("e.g. join"),
                    }
                ),
            )

            def __init__(self, org, branding, *args, **kwargs):
                super().__init__(org, branding, *args, **kwargs)

                self.fields["name"].widget.attrs["placeholder"] = _("e.g. Registration")

                self.fields["flow_type"] = forms.ChoiceField(
                    label=_("Type"),
                    choices=Flow.TYPE_CHOICES[:3],  # exclude SURVEY from options
                    widget=SelectWidget(
                        attrs={"widget_only": False},
                        option_attrs={
                            Flow.TYPE_BACKGROUND: {"icon": "flow_background"},
                            Flow.TYPE_SURVEY: {"icon": "flow_surveyor"},
                            Flow.TYPE_VOICE: {"icon": "flow_ivr"},
                        },
                    ),
                )

                self.fields["base_language"] = forms.ChoiceField(
                    label=_("Language"),
                    help_text=_("Additional languages can be added later."),
                    initial=org.flow_languages[0],
                    choices=languages.choices(org.flow_languages),
                    widget=SelectWidget(attrs={"widget_only": False}),
                )

            class Meta:
                model = Flow
                fields = ("name", "keyword_triggers", "flow_type", "base_language")
                widgets = {"name": InputWidget()}

        form_class = Form
        success_url = "uuid@flows.flow_editor"
        submit_button_name = _("Create")

        def derive_exclude(self):
            return ["base_language"] if not self.request.org.flow_languages else []

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.request.org
            kwargs["branding"] = self.request.branding
            return kwargs

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["has_flows"] = self.request.org.flows.filter(deleted_on=None).count() > 0
            return context

        def save(self, obj):
            self.object = Flow.create(
                self.request.org,
                self.request.user,
                obj.name,
                flow_type=obj.flow_type,
                expires_after_minutes=Flow.EXPIRES_DEFAULTS[obj.flow_type],
                base_language=obj.base_language,
                create_revision=True,
            )

        def post_save(self, obj):
            user = self.request.user
            org = self.request.org

            # create a triggers if user provided keywords
            keywords = self.form.cleaned_data["keyword_triggers"]
            if keywords:
                Trigger.create(
                    org,
                    user,
                    Trigger.TYPE_KEYWORD,
                    flow=obj,
                    keywords=keywords,
                    match_type=Trigger.MATCH_FIRST_WORD,
                )

            return obj

    class Delete(BaseDependencyDeleteModal):
        cancel_url = "uuid@flows.flow_editor"
        success_url = "@flows.flow_list"

    class Copy(OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
        fields = []

        def form_valid(self, form):
            # the menu hides this action at the limit, but the endpoint can still be posted to directly
            if Flow.is_limit_reached(self.request.org):
                messages.error(
                    self.request,
                    _(
                        "You have reached the per-workspace limit and must delete existing ones before you can "
                        "create new ones."
                    ),
                )
                return HttpResponseRedirect(reverse("flows.flow_editor", args=[self.object.uuid]))

            copy = self.object.clone(self.request.user)

            # redirect to the newly created flow
            return HttpResponseRedirect(reverse("flows.flow_editor", args=[copy.uuid]))

    class Update(BaseUpdateModal):
        class BaseForm(BaseFlowForm):
            class Meta:
                model = Flow
                fields = ("name",)
                widgets = {"name": InputWidget()}

        class SurveyForm(BaseForm):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)

            class Meta:
                model = Flow
                fields = ("name",)
                widgets = {"name": InputWidget()}

        class BaseOnlineForm(BaseFlowForm):
            keyword_triggers = forms.CharField(
                required=False,
                label=_("Keyword triggers"),
                help_text=_("Contacts who send any of these keywords will start this flow."),
                widget=SelectWidget(
                    attrs={
                        "widget_only": False,
                        "multi": True,
                        "searchable": True,
                        "tags": True,
                        "space_select": True,
                        "placeholder": _("e.g. join"),
                    }
                ),
            )

            expires_after_minutes = forms.ChoiceField(
                label=_("Expire inactive contacts"),
                initial=Flow.EXPIRES_DEFAULTS[Flow.TYPE_VOICE],
                choices=Flow.EXPIRES_CHOICES[Flow.TYPE_VOICE],
                widget=SelectWidget(attrs={"widget_only": False}),
            )

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)

                existing_keywords = set()
                triggers = self.instance.triggers.filter(is_archived=False, trigger_type=Trigger.TYPE_KEYWORD)
                for trigger in triggers.exclude(match_type=Trigger.MATCH_PHRASE):
                    existing_keywords.update(trigger.keywords)

                self.fields["keyword_triggers"].initial = list(sorted(existing_keywords))

        class VoiceForm(BaseOnlineForm):
            ivr_retry = forms.ChoiceField(
                label=_("Retry call if unable to connect"),
                help_text=_("Calls are retried up to three times at this interval."),
                initial=60,
                choices=Call.RETRY_CHOICES,
                widget=SelectWidget(attrs={"widget_only": False}),
            )

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)

                self.fields["ivr_retry"].initial = (
                    self.instance.ivr_retry if self.instance.ivr_retry is not None else 60
                )

            class Meta:
                model = Flow
                fields = ("name", "keyword_triggers", "expires_after_minutes", "ignore_triggers", "ivr_retry")
                widgets = {"name": InputWidget(), "ignore_triggers": CheckboxWidget()}
                help_texts = {"ignore_triggers": _("Contacts in this flow won't be interrupted by keyword triggers.")}

        class MessagingForm(BaseOnlineForm):
            expires_after_minutes = forms.ChoiceField(
                label=_("Expire inactive contacts"),
                initial=Flow.EXPIRES_DEFAULTS[Flow.TYPE_MESSAGE],
                choices=Flow.EXPIRES_CHOICES[Flow.TYPE_MESSAGE],
                widget=SelectWidget(attrs={"widget_only": False}),
            )

            class Meta:
                model = Flow
                fields = ("name", "keyword_triggers", "expires_after_minutes", "ignore_triggers")
                widgets = {"name": InputWidget(), "ignore_triggers": CheckboxWidget()}
                help_texts = {"ignore_triggers": _("Contacts in this flow won't be interrupted by keyword triggers.")}

        success_url = "uuid@flows.flow_editor"
        form_classes = {
            Flow.TYPE_MESSAGE: MessagingForm,
            Flow.TYPE_VOICE: VoiceForm,
            Flow.TYPE_SURVEY: SurveyForm,
            Flow.TYPE_BACKGROUND: BaseForm,
        }

        def get_form_class(self):
            return self.form_classes[self.object.flow_type]

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.request.org
            kwargs["branding"] = self.request.branding
            return kwargs

        def pre_save(self, obj):
            obj = super().pre_save(obj)

            if "ivr_retry" in self.form.cleaned_data:
                obj.ivr_retry = int(self.form.cleaned_data["ivr_retry"])

            return obj

        def post_save(self, obj):
            keyword_triggers = self.form.cleaned_data.get("keyword_triggers")

            if keyword_triggers is not None:
                self.update_triggers(obj, self.request.user, keyword_triggers)

            return obj

        def update_triggers(self, flow, user, new_keywords: list):
            existing_keywords = set()

            # update existing keyword triggers for this flow, archiving any that are no longer valid
            triggers = flow.triggers.filter(trigger_type=Trigger.TYPE_KEYWORD, deleted_on=None).exclude(
                match_type=Trigger.MATCH_PHRASE
            )
            for trigger in triggers.filter(is_archived=False):
                if set(trigger.keywords).issubset(new_keywords):
                    existing_keywords.update(trigger.keywords)
                else:
                    trigger.archive(user)

            missing_keywords = [k for k in new_keywords if k not in existing_keywords]

            if missing_keywords:
                # look for archived trigger, with default empty settings, whose keywords match, that we can restore
                archived = triggers.filter(
                    keywords__contains=missing_keywords,
                    keywords__contained_by=new_keywords,
                    channel=None,
                    groups=None,
                    exclude_groups=None,
                    is_archived=True,
                ).first()

                if archived:
                    archived.restore(user)
                else:
                    Trigger.create(
                        flow.org,
                        user,
                        Trigger.TYPE_KEYWORD,
                        flow,
                        keywords=missing_keywords,
                        match_type=Trigger.MATCH_FIRST_WORD,
                    )

    class BaseList(BaseListComponentView):
        permission = "flows.flow_list"
        title = _("Flows")
        default_template = "flows/flow_list.html"
        default_order = ("-saved_on",)
        search_fields = ("name__icontains",)
        list_endpoint = "api.internal.flows"

        BULK_ACTION_CONFIG = {
            "label": {
                "label": _("Label"),
                "icon": "label",
                "labelsEndpoint": "/api/internal/flow_labels.json",
            },
            "export-results": {"label": _("Export Results"), "icon": "export", "clientOnly": True},
            "archive": {"label": _("Archive"), "icon": "archive"},
            "restore": {"label": _("Restore"), "icon": "restore"},
        }

        def derive_bulk_action_config(self, key: str) -> dict:
            cfg = super().derive_bulk_action_config(key)
            if key == "label":
                # the dropdown's "New Label…" row only renders for viewers who can create labels
                cfg["allowCreate"] = self.has_org_perm("flows.flowlabel_create")
            return cfg

        def apply_bulk_action(self, user, action, objects, label):
            super().apply_bulk_action(user, action, objects, label)

            if action == "archive":
                ignored = objects.filter(is_archived=False)
                if ignored.exists():
                    flow_names = ", ".join(f.name for f in ignored)
                    raise forms.ValidationError(
                        _(
                            "The following flows with active campaigns or ongoing runs cannot be "
                            "archived: %(flows)s. Runs can be interrupted from the editor."
                        )
                        % {"flows": flow_names}
                    )

        def get_bulk_action_labels(self):
            return self.request.org.flow_labels.filter(deleted_on=None).order_by(Lower("name"))

        def build_context_menu(self, menu):
            if self.has_org_perm("flows.flow_create") and not self.is_limit_reached:
                menu.add_modax(
                    _("New Flow"),
                    "new-flow",
                    f"{reverse('flows.flow_create')}",
                    title=_("New Flow"),
                    primary=True,
                    as_button=True,
                )

            if self.has_org_perm("flows.flowlabel_create"):
                menu.add_modax(
                    _("New Label"),
                    "new-flow-label",
                    f"{reverse('flows.flowlabel_create')}",
                    title=_("New Label"),
                    on_submit="handleCreateLabelModalSubmitted()",
                )

            if self.has_org_perm("orgs.orgimport_create"):
                menu.add_link(_("Import"), reverse("orgs.orgimport_create"))
            if self.has_org_perm("orgs.org_export"):
                menu.add_link(_("Export"), reverse("orgs.org_export"))

    class Archived(BaseList):
        title = _("Archived")
        bulk_actions = ("restore",)
        default_order = ("-created_on",)
        subtitle = _("These flows have been archived and can no longer be started.")

        def derive_list_query(self) -> str:
            return "folder=archived"

        def derive_queryset(self, *args, **kwargs):
            return super().derive_queryset(*args, **kwargs).filter(deleted_on=None, is_archived=True)

    class List(BaseList):
        title = _("Active")
        bulk_actions = ("label", "export-results", "archive")
        menu_path = "/flow/active"

        def derive_queryset(self, *args, **kwargs):
            queryset = super().derive_queryset(*args, **kwargs)
            queryset = queryset.filter(deleted_on=None, is_archived=False)
            return queryset

    class Filter(BaseList, OrgObjPermsMixin):
        add_button = True
        bulk_actions = ("label", "export-results")
        slug_url_kwarg = "uuid"

        def derive_menu_path(self):
            return f"/flow/labels/{self.label.uuid}"

        def derive_list_query(self) -> str:
            return f"label={self.label.uuid}"

        def build_context_menu(self, menu):
            if self.has_org_perm("flows.flow_update"):
                menu.add_modax(
                    _("Edit"),
                    "update-label",
                    f"{reverse('flows.flowlabel_update', args=[self.label.id])}",
                    title=_("Edit Label"),
                    primary=True,
                )

            if self.has_org_perm("flows.flow_delete"):
                menu.add_modax(
                    _("Delete"),
                    "delete-label",
                    f"{reverse('flows.flowlabel_delete', args=[self.label.id])}",
                    title=_("Delete Label"),
                )

        @classmethod
        def derive_url_pattern(cls, path, action):
            return rf"^{path}/{action}/(?P<label_uuid>{UUID_REGEX.pattern})/$"

        def derive_title(self, *args, **kwargs):
            return self.label.name

        def get_object_org(self):
            return self.label.org

        @cached_property
        def label(self):
            return get_object_or_404(self.request.org.flow_labels, uuid=self.kwargs["label_uuid"])

        def get_queryset(self, **kwargs):
            qs = super().get_queryset(**kwargs)
            return qs.filter(org=self.request.org, labels=self.label, is_archived=False).order_by("-created_on")

    class Editor(SpaMixin, ContextMenuMixin, BaseReadView):
        def derive_menu_path(self):
            if self.object.is_archived:
                return "/flow/archived"
            return "/flow/active"

        def derive_title(self):
            return self.object.name

        def get_context_data(self, *args, **kwargs):
            context = super().get_context_data(*args, **kwargs)
            context["migrate"] = "migrate" in self.request.GET

            flow = self.object

            if flow.is_archived:
                context["mutable"] = False
                context["can_start"] = False
                context["can_simulate"] = False
            else:
                context["mutable"] = True
                context["can_start"] = flow.flow_type != Flow.TYPE_VOICE or flow.org.supports_ivr()
                context["can_simulate"] = True

            context["active_start"] = flow.get_active_start()
            context["feature_filters"] = json.dumps(self.get_features(flow.org))
            context["spec_version"] = Flow.CURRENT_SPEC_VERSION
            context["default_topic"] = json.dumps(flow.org.default_topic.as_engine_ref())
            return context

        def get_features(self, org) -> list:
            features = ["auto_translate"]

            whatsapp_channel = org.get_channel(Channel.ROLE_SEND, scheme=URN.WHATSAPP_SCHEME)

            if whatsapp_channel:
                features.append("whatsapp")
            if org.get_integrations(IntegrationType.Category.AIRTIME):
                features.append("airtime")
            if org.get_resthooks():
                features.append("resthook")
            if org.root_location_id:
                features.append("locations")

            # the editor warns on actions that need one of these and won't work without it
            if org.get_send_channel():
                features.append("messaging")
            if org.supports_ivr():
                features.append("ivr")
            if org.has_flow_email:
                features.append("email")

            return features

        def build_context_menu(self, menu):
            obj = self.get_object()

            if obj.flow_type != Flow.TYPE_SURVEY and self.has_org_perm("flows.flow_start") and not obj.is_archived:
                menu.add_modax(
                    _("Start"),
                    "start-flow",
                    f"{reverse('flows.flow_start', args=[])}?flow={obj.id}",
                    on_submit="handleFlowStarted()",
                    primary=True,
                    as_button=True,
                    disabled=True,
                )
                menu.add_modax(_("Interrupt"), "interrupt-flow", reverse("flows.flow_interrupt", args=[obj.uuid]))

            if self.has_org_perm("flows.flow_results"):
                menu.add_link(_("Results"), reverse("flows.flow_results", args=[obj.uuid]))

            menu.new_group()

            if self.has_org_perm("flows.flow_update") and not obj.is_archived:
                menu.add_modax(
                    _("Edit"),
                    "edit-flow",
                    f"{reverse('flows.flow_update', args=[obj.uuid])}",
                    title=_("Edit Flow"),
                )

            if self.has_org_perm("flows.flow_copy") and not Flow.is_limit_reached(self.request.org):
                menu.add_url_post(_("Copy"), reverse("flows.flow_copy", args=[obj.id]))

            if self.has_org_perm("flows.flow_delete"):
                menu.add_modax(
                    _("Delete"),
                    "delete-flow",
                    reverse("flows.flow_delete", args=[obj.uuid]),
                    title=_("Delete Flow"),
                )

            menu.new_group()

            if self.has_org_perm("orgs.org_export"):
                menu.add_link(_("Export Definition"), f"{reverse('orgs.org_export')}?flow={obj.id}")

    class ChangeLanguage(BaseReadView):
        """
        Used by the editor to switch a flow's base language to a fully translated language. The current base language
        text is moved into the flow's localization and the target language's translations are promoted to be the base.
        """

        # matches the sibling editor endpoints (Revisions, Activity); editing the flow is enough to change its base
        # language since an editor can already rewrite the whole definition via Revisions
        permission = "flows.flow_editor"

        # POST-only - a GET would otherwise try to render a non-existent template and 500
        http_method_names = ["post"]

        def post(self, request, *args, **kwargs):
            flow = self.get_object()

            try:
                language = json.loads(force_str(request.body)).get("language")
            except Exception:
                return JsonResponse({"status": "failure", "description": _("Invalid request.")}, status=400)

            if not language or language not in flow.org.flow_languages:
                return JsonResponse({"status": "failure", "description": _("Not a valid language.")}, status=400)

            if language == flow.base_language:
                return JsonResponse(
                    {"status": "failure", "description": _("Flow is already in this language.")}, status=400
                )

            try:
                flow_def = mailroom.get_client().flow_change_language(flow.get_definition(), language)
                revision, _issues = flow.save_revision(request.user, flow_def)
                return JsonResponse({"status": "success", "revision": revision.as_json()})

            except mailroom.FlowValidationException as e:
                error = _("Your flow failed validation. Please refresh your browser.")
                detail = str(e)
            except FlowVersionConflictException:
                error = _(
                    "Your flow has been upgraded to the latest version. "
                    "In order to continue editing, please refresh your browser."
                )
                detail = None
            except FlowUserConflictException as e:
                error = (
                    _(
                        "%s is currently editing this Flow. "
                        "Your changes will not be saved until you refresh your browser."
                    )
                    % e.other_user
                )
                detail = None
            except mailroom.RequestException:
                logger.error("Mailroom request failed", exc_info=True)
                return JsonResponse(
                    {"status": "failure", "description": _("Unable to change the flow's language.")}, status=500
                )
            except Exception:  # pragma: no cover
                logger.error("Error changing flow base language", exc_info=True)
                error = _("Your flow could not be saved. Please refresh your browser.")
                detail = None

            return JsonResponse({"status": "failure", "description": error, "detail": detail}, status=400)

    class ExportResults(BaseExportModal):
        class Form(BaseExportModal.Form):
            flows = forms.ModelMultipleChoiceField(
                Flow.objects.none(), required=True, widget=forms.MultipleHiddenInput()
            )
            extra_urns = forms.MultipleChoiceField(
                required=False,
                label=_("URNs"),
                help_text=_("Includes these URN types in addition to the one used in the flow."),
                choices=URN.SCHEME_CHOICES,
                widget=SelectMultipleWidget(),
            )
            responded_only = forms.BooleanField(
                required=False,
                label=_("Responded Only"),
                initial=True,
                help_text=_("Only includes contacts who responded."),
                widget=CheckboxWidget(),
            )

            def __init__(self, org, *args, **kwargs):
                super().__init__(org, *args, **kwargs)

                self.fields["flows"].queryset = Flow.objects.filter(org=org, deleted_on=None)

        permission = "flows.flow_results"
        form_class = Form
        export_type = ResultsExport
        success_url = "@flows.flow_list"

        def derive_initial(self):
            initial = super().derive_initial()

            flow_ids = self.request.GET.get("ids")
            if flow_ids:
                # values can be ids or uuids
                ids, uuids = [], []
                for val in flow_ids.split(","):
                    if val.isdigit():
                        ids.append(val)
                    else:
                        try:
                            uuids.append(UUID(val))
                        except ValueError:
                            pass

                flows = self.request.org.flows.filter(deleted_on=None)
                initial["flows"] = flows.filter(uuid__in=uuids) if uuids else flows.filter(id__in=ids)

            return initial

        def derive_exclude(self):
            return ["extra_urns"] if self.request.org.is_anon else []

        def create_export(self, org, user, form):
            return ResultsExport.create(
                org,
                user,
                start_date=form.cleaned_data["start_date"],
                end_date=form.cleaned_data["end_date"],
                flows=form.cleaned_data["flows"],
                with_fields=form.cleaned_data["with_fields"],
                with_groups=form.cleaned_data["with_groups"],
                responded_only=form.cleaned_data["responded_only"],
                extra_urns=form.cleaned_data.get("extra_urns", []),
            )

    class BaseResultsView(BaseReadView):
        permission = "flows.flow_results"

    class EngagementTimeline(BaseResultsView):
        def render_to_response(self, context, **response_kwargs):
            timeline_data = self.object.get_engagement_timeline()
            chart_data = {
                "labels": timeline_data["dates"],
                "datasets": [{"label": _("Messages"), "data": timeline_data["counts"]}],
            }

            return JsonResponse({"data": chart_data})

    class EngagementProgress(BaseResultsView):
        def render_to_response(self, context, **response_kwargs):
            runs = self.object.get_run_counts()

            # convert to temba-chart format
            labels = [
                _("Ongoing"),
                _("Completed"),
                _("Expired"),
                _("Interrupted"),
            ]

            data = [
                runs[FlowRun.STATUS_ACTIVE] + runs[FlowRun.STATUS_WAITING],
                runs[FlowRun.STATUS_COMPLETED],
                runs[FlowRun.STATUS_EXPIRED],
                runs.get(FlowRun.STATUS_INTERRUPTED, 0) + runs.get(FlowRun.STATUS_FAILED, 0),
            ]

            chart_data = {
                "labels": labels,
                "datasets": [{"label": _("Progress"), "data": data}],
            }

            return JsonResponse({"data": chart_data})

    class EngagementDow(BaseResultsView):
        def render_to_response(self, context, **response_kwargs):
            dow_counts = self.object.get_engagement_by_weekday()

            # convert to chart.js format
            labels = []
            data = []

            for day_index in range(0, 7):
                base_date = datetime(2023, 1, 1)  # Sunday
                count = dow_counts.get(day_index, 0)
                day_date = base_date + timedelta(days=day_index)
                labels.append(day_date)
                data.append(count)

            chart_data = {
                "labels": labels,
                "datasets": [{"label": _("Messages"), "data": data}],
            }

            return JsonResponse({"data": chart_data})

    class EngagementHod(BaseResultsView):
        def render_to_response(self, context, **response_kwargs):
            hod_counts = self.object.get_engagement_by_hour(self.request.org.timezone)

            # convert to chart.js format
            labels = []
            data = []

            for x in range(0, 24):
                labels.append(f"{x:02d}:00")
                data.append(hod_counts.get(x, 0))

            chart_data = {
                "labels": labels,
                "datasets": [{"label": _("Messages"), "data": data}],
            }

            return JsonResponse({"data": chart_data})

    class ResultChart(BaseResultsView):
        """
        Individual chart data for analytics tab of results page.
        """

        @classmethod
        def derive_url_pattern(cls, path, action):
            return r"^%s/%s/(?P<uuid>[^/]+)/(?P<result_key>[\w\-]+)/$" % (path, action)

        def render_to_response(self, context, **response_kwargs):
            result_key = self.kwargs["result_key"]
            flow = self.object

            # get category counts for this specific result
            counts = flow.get_category_counts(result_key)
            result_data = None

            for count_data in counts:
                if count_data["key"] == result_key:
                    result_data = count_data
                    break

            if not result_data:
                return JsonResponse({"data": {"labels": [], "datasets": []}})

            # convert to chart.js format
            labels = []
            data = []

            # sort categories by count (descending), but put "Other" last
            categories = sorted(
                result_data["categories"], key=lambda c: (c["name"] == "No Response", c["name"] == "Other", -c["count"])
            )

            for category in categories:
                labels.append(category["name"])
                data.append(category["count"])

            chart_data = {"labels": labels, "datasets": [{"label": result_data["name"], "data": data}]}

            return JsonResponse({"data": chart_data})

    class Webhooks(SpaMixin, OrgPermsMixin, SmartTemplateView):
        """
        The workspace's webhook calls, newest first, paged by the UUID of the last call on a page
        """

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

    class Webhook(SpaMixin, OrgPermsMixin, SmartTemplateView):
        permission = "flows.flow_webhooks"
        title = _("Webhook Call")
        menu_path = "/flow/history/webhooks"

        @classmethod
        def derive_url_pattern(cls, path, action):
            return rf"^{path}/webhooks/(?P<uuid>{UUID_REGEX.pattern})/$"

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

    class Results(SpaMixin, ContextMenuMixin, BaseResultsView):
        def build_context_menu(self, menu):
            obj = self.get_object()

            if self.has_org_perm("flows.flow_editor"):
                menu.add_link(_("Editor"), reverse("flows.flow_editor", args=[obj.uuid]), as_button=True)

            menu.add_modax(
                _("Export"),
                "export-results",
                f"{reverse('flows.flow_export_results')}?ids={obj.id}",
                title=_("Export Results"),
            )

        def get_context_data(self, *args, **kwargs):
            context = super().get_context_data(*args, **kwargs)
            context["utcoffset"] = int(datetime.now(self.request.org.timezone).utcoffset().total_seconds() // 60)
            context["category_counts"] = self.object.get_category_counts()
            context["results"] = [r for r in self.object.info.get("results") if len(r.get("categories", [])) > 1]
            return context

    class Activity(BaseReadView):
        """
        Used by the editor for the counts on paths between nodes
        """

        permission = "flows.flow_editor"

        def get(self, request, *args, **kwargs):
            flow = self.get_object(self.get_queryset())
            active, visited = flow.get_activity()
            return JsonResponse(dict(nodes=active, segments=visited))

    class Simulate(BaseReadView):
        permission = "flows.flow_editor"

        @csrf_exempt
        def dispatch(self, *args, **kwargs):
            return super().dispatch(*args, **kwargs)

        def get(self, request, *args, **kwargs):  # pragma: needs cover
            return HttpResponseRedirect(reverse("flows.flow_editor", args=[self.get_object().uuid]))

        def post(self, request, *args, **kwargs):
            if not settings.MAILROOM_URL:  # pragma: no cover
                return JsonResponse(
                    dict(status="error", description="mailroom not configured, cannot simulate"), status=500
                )

            try:
                json_dict = json.loads(request.body)
            except Exception as e:  # pragma: needs cover
                return JsonResponse(dict(status="error", description="Error parsing JSON: %s" % str(e)), status=400)

            if isinstance(json_dict, dict) and "trigger" in json_dict:
                valid = "contact" in json_dict and isinstance(json_dict["trigger"], dict)
            elif isinstance(json_dict, dict) and "resume" in json_dict:
                valid = "contact" in json_dict and "session" in json_dict
            else:
                valid = False

            if not valid:
                return JsonResponse(
                    dict(status="error", description="Request must include a contact and a trigger or resume"),
                    status=400,
                )

            try:
                return JsonResponse(self._simulate(json_dict))
            except mailroom.RequestException:
                logger.error("Mailroom request failed", exc_info=True)

                return JsonResponse(dict(status="error", description="mailroom error"), status=500)

        def _simulate(self, req_json: dict) -> dict:
            flow = self.get_object()
            client = mailroom.get_client()

            test_channel = {
                "uuid": "440099cf-200c-4d45-a8e7-4a564f4a0e8b",
                "name": "Test Channel",
                "address": "+18005551212",
                "schemes": ["tel"],
                "roles": ["send", "receive", "call"],
                "country": "US",
            }
            test_call = "01979e0b-3072-7345-ae19-879750caaaf6"
            test_urn = "tel:+12065551212"

            # build our request body, which includes any assets that mailroom should fake
            payload = {
                "org_id": flow.org_id,
                "contact": req_json["contact"],
                "assets": {"channels": [test_channel]},
            }

            # ivr flows need a call
            if flow.flow_type == Flow.TYPE_VOICE:
                payload["call"] = {
                    "uuid": test_call,
                    "channel": {"uuid": test_channel["uuid"], "name": test_channel["name"]},
                    "urn": test_urn,
                }

            # check if we are triggering a new session
            if "trigger" in req_json:
                payload["trigger"] = req_json["trigger"]
                payload["trigger"]["user"] = self.request.user.as_engine_ref()

                return client.sim_start(payload)

            # otherwise we are resuming
            elif "resume" in req_json:
                payload["resume"] = req_json["resume"]
                payload["session"] = req_json["session"]

                return client.sim_resume(payload)

    class PreviewStart(BaseReadView):
        permission = "flows.flow_start"
        readonly_servicing = False
        slug_url_kwarg = None  # TODO switch to uuid

        blockers = {
            "no_send_channel": _(
                'To start this flow you need to <a href="%(link)s">add a channel</a> to your workspace which will allow '
                "you to send messages to your contacts."
            ),
            "no_call_channel": _(
                'To start this flow you need to <a href="%(link)s">add a voice channel</a> to your workspace which will '
                "allow you to make and receive calls."
            ),
            "no_send_channel_ask": _(
                "To start this flow an administrator needs to add a channel to your workspace which will allow you to "
                "send messages to your contacts."
            ),
            "no_call_channel_ask": _(
                "To start this flow an administrator needs to add a voice channel to your workspace which will allow "
                "you to make and receive calls."
            ),
            "outbox_full": _(
                "You have too many messages queued in your outbox. Please wait for these messages to send and then try again."
            ),
            "too_many_recipients": _(
                "Your channels cannot send fast enough to reach all of the selected contacts in a reasonable time. "
                "Select fewer contacts to continue."
            ),
        }

        warnings = {
            "already_starting": _(
                "A flow is already starting. To avoid confusion, make sure you are not targeting the same contacts before continuing."
            ),
            "no_templates": _(
                "This flow does not use message templates. You may still start this flow but WhatsApp contacts who "
                "have not sent an incoming message in the last 24 hours may not receive it."
            ),
            "too_many_recipients": _(
                "Your channels will likely take over a day to reach all of the selected contacts. Consider "
                "selecting fewer contacts before continuing."
            ),
            "templates_cost": _(
                "This flow uses message templates which may incur additional fees from your channel provider."
            ),
        }

        def get_blockers(self, flow, send_time) -> list:
            blockers = []

            if flow.org.is_outbox_full():
                blockers.append(self.blockers["outbox_full"])
            if flow.org.send_blocker:
                blockers.append(flow.org.send_blocker)

            hours = send_time / timedelta(hours=1)
            if settings.SEND_HOURS_BLOCK and hours >= settings.SEND_HOURS_BLOCK:
                blockers.append(self.blockers["too_many_recipients"])

            if flow.flow_type == Flow.TYPE_MESSAGE and not flow.org.get_send_channel():
                blockers.append(self.get_no_channel_blocker("no_send_channel"))
            elif flow.flow_type == Flow.TYPE_VOICE and not flow.org.get_call_channel():
                blockers.append(self.get_no_channel_blocker("no_call_channel"))

            return blockers

        def get_no_channel_blocker(self, key: str) -> str:
            # users who can't add channels themselves can't follow a link to do so
            if self.has_org_perm("channels.channel_claim"):
                return self.blockers[key] % {"link": reverse("channels.channel_claim")}
            return self.blockers[f"{key}_ask"]

        def get_warnings(self, features, flow, query, send_time) -> list:
            warnings = []
            hours = send_time / timedelta(hours=1)
            if settings.SEND_HOURS_WARNING and hours >= settings.SEND_HOURS_WARNING:
                warnings.append(self.warnings["too_many_recipients"])

            templates = flow.get_dependencies_metadata("template")

            # if we have a whatsapp channel that requires a message template; exclude twilio whatsApp
            whatsapp_channel = flow.org.channels.filter(
                role__contains=Channel.ROLE_SEND, schemes__contains=[URN.WHATSAPP_SCHEME], deleted_on=None
            ).exclude(channel_type__in=["TWA"])
            if whatsapp_channel:
                if not templates:
                    warnings.append(self.warnings["no_templates"])

                # check that this template is synced and ready to go
                for ref in templates:
                    template = flow.org.templates.filter(uuid=ref["uuid"]).first()
                    if not template:
                        warnings.append(
                            _("The message template %(name)s does not exist on your account and cannot be sent.")
                            % {"name": ref["name"]}
                        )
                    elif not template.is_approved():
                        warnings.append(
                            _("Your message template %(name)s is not approved and cannot be sent.")
                            % {"name": template.name}
                        )

            # warn about potential template costs if the flow uses templates and brand has cost warnings enabled
            if "cost_warnings" in features and templates:
                warnings.append(self.warnings["templates_cost"])

            if FlowStart.has_unfinished(flow.org):
                warnings.append(self.warnings["already_starting"])

            return warnings

        def post(self, request, *args, **kwargs):
            payload = json.loads(request.body)
            include = mailroom.Inclusions(**payload.get("include", {}))
            exclude = mailroom.Exclusions(**payload.get("exclude", {}))
            flow = self.get_object()

            if flow and flow.flow_type == Flow.TYPE_BACKGROUND:
                exclude.in_a_flow = False

            try:
                query, total = FlowStart.preview(flow, include=include, exclude=exclude)
            except mailroom.QueryValidationException as e:
                return JsonResponse({"query": "", "total": 0, "error": str(e)}, status=400)

            # calculate the estimated send time
            send_time = flow.org.get_estimated_send_time(total)

            return JsonResponse(
                {
                    "query": query,
                    "total": total,
                    "warnings": self.get_warnings(request.branding.get("features", []), flow, query, send_time),
                    "blockers": self.get_blockers(flow, send_time),
                    "send_time": send_time.total_seconds(),
                }
            )

    class Start(ModalFormMixin, OrgPermsMixin, SmartFormView):
        class Form(forms.ModelForm):
            flow = TembaChoiceField(
                queryset=Flow.objects.none(),
                required=True,
                widget=SelectWidget(
                    attrs={"placeholder": _("Select a flow to start"), "widget_only": True, "searchable": True}
                ),
            )

            contact_search = forms.JSONField(
                required=True,
                widget=ContactSearchWidget(
                    attrs={
                        "widget_only": True,
                        "placeholder": _("Enter contact query"),
                    }
                ),
            )

            def __init__(self, org, flow, contact, **kwargs):
                super().__init__(**kwargs)
                self.org = org

                self.fields["flow"].queryset = org.flows.filter(
                    flow_type__in=(Flow.TYPE_MESSAGE, Flow.TYPE_VOICE, Flow.TYPE_BACKGROUND),
                    is_archived=False,
                    deleted_on=None,
                ).order_by(Lower("name"))

                if contact:
                    # seeded from a single contact (e.g. their read page) so recipients can't be
                    # changed, and if they're in a flow the user must confirm interrupting it
                    search_attrs = self.fields["contact_search"].widget.attrs
                    search_attrs["fixed"] = True
                    current_flow = contact.get_current_flow()
                    if current_flow:
                        search_attrs["current_flow"] = current_flow.name

                if flow:
                    self.fields["flow"].widget = forms.HiddenInput(
                        attrs={"placeholder": _("Select a flow to start"), "widget_only": True, "searchable": True}
                    )

                    search_attrs = self.fields["contact_search"].widget.attrs
                    search_attrs["endpoint"] = reverse("flows.flow_preview_start", args=[flow.id])
                    search_attrs["started_previously"] = True
                    search_attrs["not_seen_since_days"] = True
                    if flow.flow_type != Flow.TYPE_BACKGROUND:
                        search_attrs["in_a_flow"] = True

            def clean_contact_search(self):
                # the page only hides the start button when there's a blocker, and mailroom delivers for restricted
                # orgs
                if self.org.send_blocker:
                    raise ValidationError(self.org.send_blocker)

                contact_search = self.cleaned_data.get("contact_search")
                recipients = contact_search.get("recipients", [])

                if contact_search["advanced"] and ("query" not in contact_search or not contact_search["query"]):
                    raise ValidationError(_("A contact query is required."))

                if not contact_search["advanced"] and len(recipients) == 0:
                    raise ValidationError(_("Contacts or groups are required."))

                if contact_search["advanced"]:
                    try:
                        contact_search["parsed_query"] = (
                            mailroom.get_client()
                            .contact_parse_query(self.org, contact_search["query"], parse_only=True)
                            .query
                        )
                    except mailroom.QueryValidationException as e:
                        raise ValidationError(str(e))

                return contact_search

            class Meta:
                model = Flow
                fields = ("flow", "contact_search")

        form_class = Form
        submit_button_name = _("Start")
        success_url = "hide"

        def derive_initial(self):
            org = self.request.org
            contact_uuids = [u for u in self.request.GET.get("c", "").split(",") if is_uuid(u)]
            contacts = org.contacts.filter(uuid__in=contact_uuids, deleted_on=None)
            recipients = []
            for contact in contacts:
                urn = contact.get_urn()
                if urn:
                    urn = urn.get_display(org=org, international=True)
                recipients.append({"id": str(contact.uuid), "name": contact.name, "urn": urn, "type": "contact"})

            exclusions = settings.DEFAULT_EXCLUSIONS.copy()

            if self.flow and self.flow.flow_type == Flow.TYPE_BACKGROUND:
                del exclusions["in_a_flow"]

            return {
                "contact_search": {
                    "recipients": recipients,
                    "advanced": False,
                    "query": "",
                    "exclusions": exclusions,
                },
                "flow": self.flow.id if self.flow else None,
            }

        @cached_property
        def flow(self) -> Flow:
            flow_id = self.request.GET.get("flow", None)
            return self.request.org.flows.filter(id=flow_id, deleted_on=None).first() if flow_id else None

        @cached_property
        def contact(self):
            """
            When seeded with a single contact (e.g. from their read page or a ticket) the start is
            locked to that contact.
            """
            uuids = [u for u in self.request.GET.get("c", "").split(",") if is_uuid(u)]
            if len(uuids) == 1:
                return self.request.org.contacts.filter(uuid=uuids[0], deleted_on=None).first()
            return None

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.request.org
            kwargs["flow"] = self.flow
            kwargs["contact"] = self.contact
            return kwargs

        def form_valid(self, form):
            contact_search = form.cleaned_data["contact_search"]
            flow = form.cleaned_data["flow"]

            exclusions = contact_search.get("exclusions", {})

            if self.contact:
                groups, contacts, query = [], [self.contact], None
                # user has already confirmed interrupting the contact's current flow
                exclusions = {k: v for k, v in exclusions.items() if k != "in_a_flow"}
            else:
                recipients = contact_search.get("recipients", [])
                groups, contacts = ContactSearchWidget.parse_recipients(self.request.org, recipients)
                query = contact_search["parsed_query"] if "parsed_query" in contact_search else None

            flow.start(
                self.request.user,
                groups=groups,
                contacts=contacts,
                query=query,
                exclude=Exclusions(**exclusions),
            )
            return super().form_valid(form)

    class Interrupt(BaseUpdateModal):
        class Form(forms.Form):
            archive = forms.BooleanField(
                required=False,
                label=_("Archive Flow"),
                help_text=_("Prevents new contacts from entering the flow."),
                widget=CheckboxWidget(),
            )

            def __init__(self, instance, org, **kwargs):
                super().__init__(**kwargs)

        form_class = Form
        fields = ("archive",)
        permission = "flows.flow_start"
        submit_button_name = _("Interrupt")
        success_url = "hide"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            flow = self.get_object()
            counts = flow.get_run_counts()
            context["run_count"] = counts[FlowRun.STATUS_ACTIVE] + counts[FlowRun.STATUS_WAITING]
            context["can_interrupt"] = self._can_interrupt(flow)
            context["can_archive"] = self._can_archive(flow)
            return context

        def form_valid(self, form):
            flow = self.get_object()

            if self._can_interrupt(flow):
                mailroom.get_client().flow_interrupt(flow.org, flow)

                # Archive the flow if requested, but not if it has active campaign events
                if form.cleaned_data.get("archive") and self._can_archive(flow):
                    flow.archive(self.request.user, interrupt_sessions=False)

            return self.render_modal_response(form)

        def _can_interrupt(self, flow) -> bool:
            # Check if an interruption is already in progress
            r = get_valkey_connection()
            progress_key = f"interrupt_flow_progress:{flow.id}"
            progress_value = r.get(progress_key)

            return not progress_value or int(progress_value) == 0

        def _can_archive(self, flow) -> bool:
            return not CampaignEvent.objects.filter(
                deleted_on=None, flow=flow, campaign__org=flow.org, campaign__is_archived=False
            ).exists()

    class Assets(OrgPermsMixin, SmartTemplateView):
        """
        TODO update editor to use API endpoint instead of this
        """

        @classmethod
        def derive_url_pattern(cls, path, action):
            return rf"^{path}/{action}/(?P<org>\d+)/(?P<fingerprint>[\w-]+)/(?P<type>language)/((?P<uuid>[a-z0-9-]{{36}})/)?$"

        def derive_org(self):
            if not hasattr(self, "org"):
                self.org = Org.objects.get(id=self.kwargs["org"])
            return self.org

        def get(self, *args, **kwargs):
            org = self.derive_org()

            results = [{"iso": code, "name": languages.get_name(code)} for code in org.flow_languages]
            return JsonResponse({"results": sorted(results, key=lambda lang: lang["name"])})


class FlowLabelForm(UniqueNameMixin, forms.ModelForm):
    name = forms.CharField(required=True, widget=InputWidget(), label=_("Name"))
    flows = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, org, *args, **kwargs):
        self.org = org

        super().__init__(*args, **kwargs)

    class Meta:
        model = FlowLabel
        fields = ("name",)


class FlowLabelCRUDL(SmartCRUDL):
    model = FlowLabel
    actions = ("create", "update", "delete")

    class Delete(ModalFormMixin, OrgObjPermsMixin, SmartDeleteView):
        fields = ("uuid",)
        success_url = "@flows.flow_list"
        cancel_url = "@flows.flow_list"
        submit_button_name = _("Delete")

        def get_success_url(self):
            return reverse("flows.flow_list")

        def post(self, request, *args, **kwargs):
            self.object = self.get_object()
            self.object.delete()
            return self.render_modal_response()

    class Update(ModalFormMixin, OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
        form_class = FlowLabelForm
        success_url = "uuid@flows.flow_filter"
        submit_button_name = _("Save")

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.request.org
            return kwargs

    class Create(ModalFormMixin, OrgPermsMixin, SmartCreateView):
        fields = ("name", "flows")
        form_class = FlowLabelForm
        submit_button_name = _("Create")

        def get_success_url(self):
            return reverse("flows.flow_filter", args=[self.object.uuid])

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.request.org
            return kwargs

        def save(self, obj):
            self.object = FlowLabel.create(self.request.org, self.request.user, obj.name)

        def post_save(self, obj, *args, **kwargs):
            obj = super().post_save(obj, *args, **kwargs)

            # this field can be seeded with ids or uuids
            if self.form.cleaned_data["flows"]:
                ids, uuids = [], []
                for val in self.form.cleaned_data["flows"].split(","):
                    if val.isdigit():
                        ids.append(val)
                    else:
                        try:
                            uuids.append(UUID(val))
                        except ValueError:
                            pass

                flows = obj.org.flows.filter(deleted_on=None)
                flows = flows.filter(uuid__in=uuids) if uuids else flows.filter(id__in=ids)
                if flows:
                    obj.toggle_label(flows, add=True)

            return obj


class FlowStartCRUDL(SmartCRUDL):
    model = FlowStart
    actions = ("list", "read", "interrupt", "status")

    class List(SpaMixin, BaseListView):
        title = _("Flow Starts")
        ordering = ("-created_on",)
        select_related = ("flow", "created_by")
        paginate_by = 25
        menu_path = "/flow/history/starts"

        def derive_queryset(self, *args, **kwargs):
            qs = super().derive_queryset(*args, **kwargs)

            if self.request.GET.get("type") == "manual":
                qs = qs.filter(start_type=FlowStart.TYPE_MANUAL)
            else:
                qs = qs.filter(start_type__in=(FlowStart.TYPE_MANUAL, FlowStart.TYPE_API, FlowStart.TYPE_API_ZAPIER))

            return qs.prefetch_related("contacts", "groups")

        def get_context_data(self, *args, **kwargs):
            context = super().get_context_data(*args, **kwargs)

            filtered = False
            if self.request.GET.get("type") == "manual":
                context["url_params"] = "?type=manual&"
                filtered = True

            context["filtered"] = filtered

            FlowStartCount.bulk_annotate(context["object_list"])

            return context

    class Read(BaseReadView):
        template_name = "flows/flowstart_read.html"

        def derive_queryset(self, **kwargs):
            qs = super().derive_queryset(**kwargs)
            return qs.select_related("flow", "created_by").prefetch_related("contacts", "groups")

        def get_context_data(self, *args, **kwargs):
            context = super().get_context_data(*args, **kwargs)

            FlowStartCount.bulk_annotate([self.object])

            return context

    class Status(BaseListView):
        permission = "flows.flowstart_list"

        def derive_queryset(self, **kwargs):
            qs = super().derive_queryset(**kwargs)
            id = self.request.GET.get("id", None)
            if id:
                qs = qs.filter(id=id)

            # the flow editor asks for the latest start a user made of its flow
            flow = self.request.GET.get("flow", None)
            if flow:
                qs = qs.filter(flow__uuid=flow, created_by__isnull=False)

            status = self.request.GET.get("status", None)
            if status:
                qs = qs.filter(status=status)

            return qs.order_by("-created_on")

        def render_to_response(self, context, **response_kwargs):
            # add run count
            FlowStartCount.bulk_annotate(context["object_list"])

            results = []
            for obj in context["object_list"]:
                # created_on as an iso date
                results.append(
                    {
                        "id": obj.id,
                        "uuid": str(obj.uuid),
                        "status": FlowStart.STATUS_SLUGS[obj.status],
                        "created_on": obj.created_on.isoformat(),
                        "modified_on": obj.modified_on.isoformat(),
                        "flow": {
                            "name": obj.flow.name,
                            "uuid": obj.flow.uuid,
                        },
                        "progress": {"total": obj.contact_count, "current": obj.run_count},
                    }
                )
            return JsonResponse({"results": results})

    class Interrupt(ModalFormMixin, OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
        default_template = "smartmin/delete_confirm.html"
        permission = "flows.flowstart_update"
        fields = ()
        submit_button_name = _("Interrupt")
        success_url = "@flows.flowstart_list"

        def post(self, request, *args, **kwargs):
            flow_start = self.get_object()
            flow_start.interrupt(self.request.user)
            return super().post(request, *args, **kwargs)
