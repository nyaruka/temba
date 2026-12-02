from datetime import timedelta

from smartmin.views import (
    SmartCreateView,
    SmartDeleteView,
    SmartFormView,
    SmartListView,
    SmartReadView,
    SmartTemplateView,
    SmartUpdateView,
)

from django import forms
from django.contrib import messages
from django.db.models.functions import Lower
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import Promise, cached_property
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from temba.channels.models import ChannelLog
from temba.contacts.models import ContactField, ContactGroup
from temba.utils import on_transaction_commit
from temba.utils.fields import SelectMultipleWidget, TembaDateField
from temba.utils.models import exclude_deleted
from temba.utils.views.mixins import ComponentFormMixin, ContextMenuMixin, ModalFormMixin, ScopedUpdateMixin, SpaMixin

from .mixins import BulkActionMixin, DependencyMixin, OrgObjPermsMixin, OrgPermsMixin


class LimitAwareMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["limit_reached"] = self.is_limit_reached
        return context

    @cached_property
    def is_limit_reached(self) -> bool:
        """
        Returns whether we've reached the org limit for this model
        """
        return hasattr(self.model, "is_limit_reached") and self.model.is_limit_reached(self.request.org)


class BaseReadView(OrgObjPermsMixin, SmartReadView):
    """
    Base detail view for an object that belong to the current org
    """

    slug_url_kwarg = "uuid"
    model_org_lookup = "org"

    def derive_queryset(self, **kwargs):
        qs = super().derive_queryset(**kwargs)

        # filter by allowed org as we'll let OrgObjPermsMixin provide a redirect
        if not self.request.user.is_staff:
            qs = qs.filter(**{f"{self.model_org_lookup}__in": self.request.user.get_orgs(self.request)})

        qs = exclude_deleted(qs)

        return qs.select_related(self.model_org_lookup)


class BaseCreateModal(ComponentFormMixin, ModalFormMixin, LimitAwareMixin, OrgPermsMixin, SmartCreateView):
    """
    Base create modal view
    """

    submit_button_name = _("Create")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["org"] = self.request.org
        return kwargs

    def pre_save(self, obj):
        obj = super().pre_save(obj)
        obj.org = self.request.org
        return obj


class BaseUpdateView(OrgObjPermsMixin, ScopedUpdateMixin, SmartUpdateView):
    """
    Base update view
    """

    slug_url_kwarg = "uuid"
    model_org_lookup = "org"
    submit_button_name = _("Save")

    def derive_queryset(self, **kwargs):
        qs = super().derive_queryset(**kwargs).filter(**{self.model_org_lookup: self.request.org})

        qs = exclude_deleted(qs)

        if hasattr(self.model, "is_system"):
            qs = qs.filter(is_system=False)

        return qs


class BaseUpdateModal(ComponentFormMixin, ModalFormMixin, BaseUpdateView):
    """
    Base update modal view
    """

    submit_button_name = _("Save")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["org"] = self.request.org
        return kwargs


class BaseDeleteModal(OrgObjPermsMixin, SmartDeleteView):
    """
    Base delete modal view
    """

    slug_url_kwarg = "uuid"
    fields = ("uuid",)
    model_org_lookup = "org"
    submit_button_name = _("Delete")

    def get_queryset(self, **kwargs):
        qs = super().get_queryset(**kwargs).filter(**{self.model_org_lookup: self.request.org})

        qs = exclude_deleted(qs)

        if hasattr(self.model, "is_system"):
            qs = qs.filter(is_system=False)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["submit_button_name"] = self.submit_button_name
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.object.soft_delete(self.request.user)

        return HttpResponseRedirect(self.get_redirect_url())


class BaseListView(LimitAwareMixin, OrgPermsMixin, SmartListView):
    """
    Base list view for objects that belong to the current org
    """

    search_max_length = 1_000

    def pre_process(self, request, *args, **kwargs):
        search = request.GET.get("search")
        if search and len(search) > self.search_max_length:
            return HttpResponse("Search query too long", status=413)

        return super().pre_process(request, *args, **kwargs)

    def derive_queryset(self, **kwargs):
        qs = super().derive_queryset(**kwargs).filter(org=self.request.org)

        qs = exclude_deleted(qs)

        return qs


class BaseListComponentView(ContextMenuMixin, BulkActionMixin, SpaMixin, BaseListView):
    """
    Base list view for pages rendered by a list component. The component fetches and pages the objects itself from
    the internal API, so this view only renders the page shell, serves its content menu, and applies bulk actions
    posted back to it. Selections and labels are posted by uuid - see BulkActionMixin.
    """

    # the internal API endpoint the component fetches from, e.g. "api.internal.contacts"
    list_endpoint = None

    # bulk action key -> config consumed by the component: a label and icon, plus optionally `clientOnly` (the action
    # opens a modal seeded with the selection rather than posting back here), `destructive`/`confirm`, or a
    # `labelsEndpoint` turning it into a dropdown of labels to add/remove the selection to/from
    BULK_ACTION_CONFIG = {}

    # optional subtitle rendered under the title
    subtitle = ""

    # whether rows can link to their channel logs - the template forwards the retention cutoff to the component when
    # the user can view logs, and the component builds the links itself
    show_channel_logs = False

    # whether the component offers a search box - the component itself is opt-in (see ContentList.searchable) and
    # the template forwards this, so set False on lists whose contents aren't usefully searchable
    allow_search = True

    # the component pages the objects itself
    paginate_by = None

    def derive_subtitle(self):
        return self.subtitle

    def derive_list_query(self) -> str:
        """
        The query string selecting what the component should fetch, e.g. "folder=active", or empty if the endpoint
        needs none
        """
        return "folder=active"

    def derive_bulk_action_config(self, key: str) -> dict:
        """
        Gets the config for the given bulk action. Views can override to vary it by requesting user.
        """
        return dict(self.BULK_ACTION_CONFIG.get(key, {}))

    def get_queryset(self, **kwargs):
        # the component fetches and pages the objects itself, so a GET page needs no object list. A POST still needs
        # the real queryset, since BulkActionMixin validates the posted `objects` against it.
        if self.request.method == "GET":
            return self.model._default_manager.none()

        return super().get_queryset(**kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # the resolved API endpoint, the subtitle, and the bulk action configs the component expects (resolved here
        # so the template stays inert)
        list_url = f"{reverse(self.list_endpoint)}.json"
        if query := self.derive_list_query():
            list_url += f"?{query}"
        context["list_url"] = list_url
        subtitle = self.derive_subtitle()
        context["list_subtitle"] = str(subtitle) if subtitle else ""
        context["list_searchable"] = self.allow_search

        user = self.request.user
        if self.show_channel_logs and (self.has_org_perm("channels.channel_logs") or user.is_staff):
            context["list_logs_after"] = ChannelLog.get_retention_cutoff().isoformat()

        actions = []
        for key in self.get_bulk_actions():
            cfg = self.derive_bulk_action_config(key)
            cfg["key"] = key
            # resolve any i18n lazy proxies so json_script doesn't choke
            actions.append({k: (str(v) if isinstance(v, Promise) else v) for k, v in cfg.items()})
        context["list_bulk_actions"] = actions

        return context


class BaseMenuView(OrgPermsMixin, SmartTemplateView):
    """
    Base view for the section menus
    """

    def create_divider(self):
        return {"type": "divider"}

    def create_space(self):  # pragma: no cover
        return {"type": "space"}

    def create_section(self, name, items=()):  # pragma: no cover
        return {"id": slugify(name), "name": name, "type": "section", "items": items}

    def create_list(self, name, href, type, initial=None):
        return {"id": name, "href": href, "type": type, "initial": initial}

    def create_modax_button(self, name, href, icon=None, on_submit=None):  # pragma: no cover
        menu_item = {"id": slugify(name), "name": name, "type": "modax-button"}
        if href:
            if href[0] == "/":  # pragma: no cover
                menu_item["href"] = href
            elif self.has_org_perm(href):
                menu_item["href"] = reverse(href)

        if on_submit:
            menu_item["on_submit"] = on_submit

        if icon:  # pragma: no cover
            menu_item["icon"] = icon

        if "href" not in menu_item:  # pragma: no cover
            return None

        return menu_item

    def create_event_button(self, name, event, icon=None):
        """
        A button (rendered like a modax button) whose click dispatches the given custom event on the document
        """
        menu_item = {"id": slugify(name), "name": name, "type": "button", "event": event}
        if icon:
            menu_item["icon"] = icon

        return menu_item

    def create_menu_item(
        self,
        menu_id=None,
        name=None,
        icon=None,
        avatar=None,
        avatar_shape=None,
        avatar_image=None,
        endpoint=None,
        href=None,
        count=None,
        perm=None,
        items=[],
        inline=False,
        bottom=False,
        popup=False,
        event=None,
        posterize=False,
        bubble=None,
        mobile=False,
    ):
        if perm and not self.has_org_perm(perm):  # pragma: no cover
            return

        menu_item = {"name": name, "inline": inline}
        menu_item["id"] = menu_id if menu_id else slugify(name)
        menu_item["bottom"] = bottom
        menu_item["popup"] = popup
        menu_item["avatar"] = avatar
        if avatar_shape:
            menu_item["avatar_shape"] = avatar_shape
        if avatar_image:
            menu_item["avatar_image"] = avatar_image
        menu_item["posterize"] = posterize
        menu_item["event"] = event
        menu_item["mobile"] = mobile

        if bubble:
            menu_item["bubble"] = bubble

        if icon:
            menu_item["icon"] = icon

        if count is not None:
            menu_item["count"] = count

        if endpoint:
            if endpoint[0] == "/":  # pragma: no cover
                menu_item["endpoint"] = endpoint
            elif perm or self.has_org_perm(endpoint):
                menu_item["endpoint"] = reverse(endpoint)

        if href:
            if href[0] == "/":
                menu_item["href"] = href
            elif perm or self.has_org_perm(href):
                menu_item["href"] = reverse(href)

        if items:  # pragma: no cover
            menu_item["items"] = [item for item in items if item is not None]

        # only include the menu item if we have somewhere to go, or it's an avatar saying who or where we are
        if "href" not in menu_item and "endpoint" not in menu_item and not (inline or popup or event or avatar):
            return None

        return menu_item

    def get_menu(self):
        return [item for item in self.derive_menu() if item is not None]

    def render_to_response(self, context, **response_kwargs):
        return JsonResponse({"results": self.get_menu()})


class BaseExportModal(ModalFormMixin, OrgPermsMixin, SmartFormView):
    """
    Base modal view for exports
    """

    class Form(forms.Form):
        MAX_FIELDS_COLS = 10
        MAX_GROUPS_COLS = 10

        start_date = TembaDateField(label=_("Start Date"))
        end_date = TembaDateField(label=_("End Date"))

        with_fields = forms.ModelMultipleChoiceField(
            ContactField.objects.none(),
            required=False,
            label=_("Fields"),
            help_text=_("Adds a column for each of these fields."),
            widget=SelectMultipleWidget(
                attrs={
                    "searchable": True,
                    "pill_type": "field",
                }
            ),
        )
        with_groups = forms.ModelMultipleChoiceField(
            ContactGroup.objects.none(),
            required=False,
            label=_("Groups"),
            help_text=_("Adds a column for membership of each of these groups."),
            widget=SelectMultipleWidget(
                attrs={
                    "searchable": True,
                    "pill_type": "group",
                }
            ),
        )

        def __init__(self, org, *args, **kwargs):
            super().__init__(*args, **kwargs)

            self.org = org
            self.fields["with_fields"].queryset = ContactField.get_fields(org).order_by(Lower("name"))
            self.fields["with_groups"].queryset = ContactGroup.get_groups(org=org, ready_only=True).order_by(
                Lower("name")
            )

        def clean_with_fields(self):
            data = self.cleaned_data["with_fields"]
            if data and len(data) > self.MAX_FIELDS_COLS:
                raise forms.ValidationError(
                    _("You can only include up to %(limit)d fields."), params={"limit": self.MAX_FIELDS_COLS}
                )

            return data

        def clean_with_groups(self):
            data = self.cleaned_data["with_groups"]
            if data and len(data) > self.MAX_GROUPS_COLS:
                raise forms.ValidationError(
                    _("You can only include up to %(limit)d groups."), params={"limit": self.MAX_GROUPS_COLS}
                )

            return data

        def clean(self):
            cleaned_data = super().clean()

            start_date = cleaned_data.get("start_date")
            end_date = cleaned_data.get("end_date")

            if start_date and start_date > timezone.now().astimezone(self.org.timezone).date():
                raise forms.ValidationError(_("Start date can't be in the future."))

            if end_date and start_date and end_date < start_date:
                raise forms.ValidationError(_("End date can't be before start date."))

            return cleaned_data

    form_class = Form
    submit_button_name = _("Export")
    success_message = _("We are preparing your export and you will get a notification when it is complete.")
    export_type = None
    readonly_servicing = False

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["org"] = self.request.org
        return kwargs

    def derive_initial(self):
        initial = super().derive_initial()

        # default to last 90 days in org timezone
        end = timezone.now()
        start = end - timedelta(days=90)

        initial["end_date"] = end.date()
        initial["start_date"] = start.date()
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["blocker"] = self.get_blocker()
        return context

    def get_blocker(self) -> str:
        if self.export_type.has_recent_unfinished(self.request.org):
            return "existing-export"

        return ""

    def form_valid(self, form):
        if self.get_blocker():
            return self.form_invalid(form)

        user = self.request.user
        org = self.request.org
        export = self.create_export(org, user, form)

        on_transaction_commit(lambda: export.start())

        messages.info(self.request, self.success_message)

        return self.render_modal_response(form)


class BaseUsagesModal(DependencyMixin, OrgObjPermsMixin, SmartReadView):
    """
    Base view for usage modals of flow dependencies
    """

    slug_url_kwarg = "uuid"
    template_name = "orgs/dependency_usages_modal.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["dependents"] = self.get_dependents(self.object)
        return context


class BaseDependencyDeleteModal(DependencyMixin, ModalFormMixin, OrgObjPermsMixin, SmartDeleteView):
    """
    Base view for delete modals of flow dependencies
    """

    slug_url_kwarg = "uuid"
    fields = ("uuid",)
    submit_button_name = _("Delete")
    template_name = "orgs/dependency_delete_modal.html"

    # warnings for soft dependencies
    type_warnings = {
        "flow": _("these may not work as expected"),  # always soft
        "campaign_event": _("these will be removed"),  # soft for fields and flows
        "trigger": _("these will be removed"),  # soft for flows
    }

    def get_queryset(self, **kwargs):
        qs = super().get_queryset(**kwargs)

        if hasattr(self.model, "is_system"):
            qs = qs.filter(is_system=False)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # get dependents and sort by soft vs hard
        all_dependents = self.get_dependents(self.object)
        soft_dependents = {}
        hard_dependents = {}
        for type_key, type_qs in all_dependents.items():
            if type_key in self.object.soft_dependent_types:
                soft_dependents[type_key] = type_qs
            else:
                hard_dependents[type_key] = type_qs

        context["soft_dependents"] = soft_dependents
        context["hard_dependents"] = hard_dependents
        context["type_warnings"] = self.type_warnings
        return context

    def post(self, request, *args, **kwargs):
        obj = self.get_object()
        obj.soft_delete(request.user)

        messages.info(request, self.derive_success_message())
        response = HttpResponse()
        response["X-Temba-Success"] = self.get_success_url()
        return response
