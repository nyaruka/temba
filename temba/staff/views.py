from collections import OrderedDict

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from smartmin.views import SmartCRUDL, SmartDeleteView, SmartFormView, SmartListView, SmartReadView, SmartUpdateView

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import Group
from django.db.models import Prefetch
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseRedirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt

from temba.orgs.models import Org, OrgRole
from temba.orgs.views import switch_to_org
from temba.users.models import User
from temba.utils import audit
from temba.utils.fields import SelectMultipleWidget
from temba.utils.views.mixins import (
    ComponentFormMixin,
    ContextMenuMixin,
    ModalFormMixin,
    ScopedUpdateMixin,
    SpaMixin,
    StaffOnlyMixin,
)


class OrgCRUDL(SmartCRUDL):
    model = Org
    actions = ("read", "update", "suspend", "list", "service")

    class Read(StaffOnlyMixin, SpaMixin, ContextMenuMixin, SmartReadView):
        def build_context_menu(self, menu):
            obj = self.get_object()
            if obj.deleted_on:
                return

            menu.add_modax(
                _("Edit"),
                "update-workspace",
                reverse("staff.org_update", args=[obj.id]),
                title=_("Edit Workspace"),
                as_button=True,
                on_submit="handleWorkspaceUpdated()",
            )

            # flagging is only done by automated checks, and only unflagging lifts it
            if obj.status == Org.STATUS_ACTIVE:
                menu.add_url_post(_("Restrict"), f"{reverse('staff.org_update', args=[obj.id])}?action=restrict")
            if obj.status != Org.STATUS_SUSPENDED:
                menu.add_modax(
                    _("Suspend"),
                    "suspend-workspace",
                    reverse("staff.org_suspend", args=[obj.id]),
                    title=_("Suspend"),
                    destructive=True,
                )
            if obj.is_flagged:
                menu.add_url_post(_("Unflag"), f"{reverse('staff.org_update', args=[obj.id])}?action=unflag")
            elif obj.status != Org.STATUS_ACTIVE:
                menu.add_url_post(_("Reactivate"), f"{reverse('staff.org_update', args=[obj.id])}?action=reactivate")

            if not obj.is_verified:
                menu.add_url_post(_("Verify"), f"{reverse('staff.org_update', args=[obj.id])}?action=verify")

            menu.new_group()
            menu.add_url_post(
                _("Service"),
                f"{reverse('staff.org_service')}?other_org={obj.id}&next={reverse('msgs.msg_inbox', args=[])}",
            )

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)

            org = self.get_object()

            users_roles = []
            for role in OrgRole:
                role_users = list(org.get_users(roles=[role]).values("id", "email"))
                if role_users:
                    users_roles.append(dict(role_display=role.display_plural, users=role_users))

            context["users_roles"] = users_roles
            context["children"] = Org.objects.filter(parent=org, deleted_on=None).order_by("-created_on", "name")
            return context

    class Suspend(StaffOnlyMixin, ModalFormMixin, ScopedUpdateMixin, SmartUpdateView):
        """
        Suspends a workspace, after warning that it cancels the messages waiting to be sent on its channels
        """

        fields = ()
        success_url = "id@staff.org_read"
        submit_button_name = _("Suspend")

        def derive_title(self):
            return None

        def save(self, obj):
            obj.suspend(Org.RESTRICTED_STAFF)
            audit.record("workspace.suspend", org=obj)
            return obj

    class List(StaffOnlyMixin, SpaMixin, SmartListView):
        fields = ("name", "owner", "timezone", "created_on")
        default_order = ("-created_on",)
        search_fields = ("name__icontains", "created_by__email__iexact", "config__icontains")
        link_fields = ("name", "owner")
        UNSUSPENDED = (Org.STATUS_ACTIVE, Org.STATUS_RESTRICTED)

        filters = (
            ("all", _("All"), dict(), ("-created_on",)),
            ("anon", _("Anonymous"), dict(is_anon=True, status__in=UNSUSPENDED), None),
            ("internal", _("Internal"), dict(is_internal=True), None),
            ("flagged", _("Flagged"), dict(status=Org.STATUS_RESTRICTED, status_reason=Org.RESTRICTED_FLAGGED), None),
            ("restricted", _("Restricted"), dict(status=Org.STATUS_RESTRICTED), None),
            ("suspended", _("Suspended"), dict(status=Org.STATUS_SUSPENDED), None),
            ("verified", _("Verified"), dict(config__verified=True, status__in=UNSUSPENDED), None),
        )

        @csrf_exempt
        def dispatch(self, *args, **kwargs):
            return super().dispatch(*args, **kwargs)

        def get_filter(self):
            obj_filter = self.request.GET.get("filter", "all")
            for filter in self.filters:
                if filter[0] == obj_filter:
                    return filter

        def derive_title(self):
            filter = self.get_filter()
            if filter:
                return filter[1]
            return super().derive_title()

        def derive_menu_path(self):
            return f"/staff/workspaces/{self.request.GET.get('filter', 'all')}"

        def get_owner(self, obj):
            owner = obj.get_owner()
            return f"{owner.name} ({owner.email})"

        def derive_queryset(self, **kwargs):
            qs = super().derive_queryset(**kwargs).filter(deleted_on=None)
            filter = self.get_filter()
            if filter:
                _, _, filter_kwargs, ordering = filter
                qs = qs.filter(**filter_kwargs)
                if ordering:
                    qs = qs.order_by(*ordering)
                else:
                    qs = qs.order_by(*self.default_order)
            else:
                qs = qs.exclude(status=Org.STATUS_SUSPENDED).order_by(*self.default_order)

            return qs

        def derive_ordering(self):
            # we do this in derive queryset for simplicity
            return None

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["filter"] = self.request.GET.get("filter", "all")
            context["filters"] = self.filters
            return context

        def lookup_field_link(self, context, field, obj):
            if field == "owner":
                owner = obj.get_owner()
                return reverse("staff.user_update", args=[owner.pk])
            return super().lookup_field_link(context, field, obj)

    class Update(StaffOnlyMixin, ModalFormMixin, ComponentFormMixin, ScopedUpdateMixin, SmartUpdateView):
        ACTION_UNFLAG = "unflag"
        ACTION_RESTRICT = "restrict"
        ACTION_REACTIVATE = "reactivate"
        ACTION_VERIFY = "verify"

        class Form(forms.ModelForm):
            features = forms.MultipleChoiceField(
                choices=Org.FEATURES_CHOICES,
                widget=SelectMultipleWidget(),
                required=False,
            )
            is_internal = forms.BooleanField(
                label=_("Internal"),
                help_text=_("An internal or testing workspace rather than one in real use."),
                required=False,
            )
            admin_groups = forms.ModelMultipleChoiceField(
                queryset=Group.objects.none(),
                help_text=_("Members of these groups administer this workspace."),
                widget=SelectMultipleWidget(),
                required=False,
            )

            def __init__(self, org, *args, **kwargs):
                super().__init__(*args, **kwargs)

                self.fields["admin_groups"].queryset = Group.objects.filter(name__in=settings.ADMIN_GROUPS).order_by(
                    "name"
                )

                self.limits_rows = []
                self.add_limits_fields(org)

                self.fields["is_internal"] = self.fields.pop("is_internal")  # after the limits

            def clean(self):
                super().clean()

                limits = dict()
                for row in self.limits_rows:
                    if self.cleaned_data.get(row["limit_field_key"]):
                        limits[row["limit_type"]] = self.cleaned_data.get(row["limit_field_key"])

                self.cleaned_data["limits"] = limits

                return self.cleaned_data

            def add_limits_fields(self, org: Org):
                for limit_type in settings.ORG_LIMIT_DEFAULTS.keys():
                    field = forms.IntegerField(
                        label=limit_type.capitalize(),
                        required=False,
                        initial=org.limits.get(limit_type),
                        # staff-only, so the default can show as the placeholder since an empty field takes it
                        widget=forms.TextInput(attrs={"placeholder": str(settings.ORG_LIMIT_DEFAULTS[limit_type])}),
                    )
                    field_key = f"{limit_type}_limit"

                    self.fields.update(OrderedDict([(field_key, field)]))
                    self.limits_rows.append({"limit_type": limit_type, "limit_field_key": field_key})

            class Meta:
                model = Org
                fields = ("name", "features", "is_anon", "is_internal", "admin_groups")

        form_class = Form
        success_url = "id@staff.org_read"
        submit_button_name = _("Save")

        def derive_title(self):
            return None

        def get_form_kwargs(self):
            kwargs = super().get_form_kwargs()
            kwargs["org"] = self.get_object()
            return kwargs

        def post(self, request, *args, **kwargs):
            if "action" in request.POST:
                action = request.POST["action"]
                obj = self.get_object()

                if action == self.ACTION_UNFLAG:
                    obj.unflag()
                elif action == self.ACTION_RESTRICT:
                    obj.restrict(Org.RESTRICTED_STAFF)
                elif action == self.ACTION_REACTIVATE:
                    obj.reactivate()
                elif action == self.ACTION_VERIFY:
                    obj.verify()
                else:
                    return HttpResponseBadRequest()

                audit.record(f"workspace.{action}", org=obj)

                return HttpResponseRedirect(reverse("staff.org_read", args=[obj.id]))

            return super().post(request, *args, **kwargs)

        def pre_save(self, obj):
            obj = super().pre_save(obj)

            cleaned_data = self.form.cleaned_data

            obj.limits = cleaned_data["limits"]
            return obj

        def post_save(self, obj):
            obj = super().post_save(obj)

            audit.record(
                "workspace.staff_updated",
                org=obj,
                is_anon=obj.is_anon,
                is_internal=obj.is_internal,
                features=obj.features,
                admin_groups=sorted(g.name for g in obj.admin_groups.all()),
            )
            return obj

    class Service(StaffOnlyMixin, SmartFormView):
        class ServiceForm(forms.Form):
            other_org = forms.ModelChoiceField(queryset=Org.objects.all(), widget=forms.HiddenInput())
            next = forms.CharField(widget=forms.HiddenInput(), required=False)

            def __init__(self, *args, **kwargs):
                super().__init__(**kwargs)
                self.fields["other_org"].queryset = Org.objects.filter(deleted_on=None)

        form_class = ServiceForm
        fields = ("other_org", "next")

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["other_org"] = Org.objects.filter(deleted_on=None, id=self.request.GET.get("other_org")).first()
            context["next"] = self.request.GET.get("next", "")
            return context

        def derive_initial(self):
            initial = super().derive_initial()
            initial["other_org"] = self.request.GET.get("other_org", "")
            initial["next"] = self.request.GET.get("next", "")
            return initial

        # valid form means we set our org and redirect to next
        def form_valid(self, form):
            audit.record("workspace.serviced", org=form.cleaned_data["other_org"])

            switch_to_org(self.request, form.cleaned_data["other_org"])
            success_url = form.cleaned_data["next"] or reverse("orgs.org_start")
            return HttpResponseRedirect(success_url)

        # invalid form login 'logs out' the user from the org and takes them to the root
        def form_invalid(self, form):
            switch_to_org(self.request, None)
            return HttpResponseRedirect(reverse("staff.org_list"))


class UserCRUDL(SmartCRUDL):
    model = User
    actions = ("read", "update", "delete", "list")

    class Read(StaffOnlyMixin, ContextMenuMixin, SpaMixin, SmartReadView):
        fields = ("email", "date_joined")
        menu_path = "/staff/users/all"

        def build_context_menu(self, menu):
            obj = self.get_object()
            menu.add_modax(
                _("Edit"),
                "user-update",
                reverse("staff.user_update", args=[obj.id]),
                title=_("Edit User"),
                as_button=True,
            )

            if not obj.is_verified():
                menu.add_url_post(_("Verify"), f"{reverse('staff.user_update', args=[obj.id])}?action=verify")
            else:
                menu.add_url_post(_("Unverify"), f"{reverse('staff.user_update', args=[obj.id])}?action=unverify")

            if obj.is_mfa_enabled:
                menu.add_url_post(_("Disable MFA"), f"{reverse('staff.user_update', args=[obj.id])}?action=disable-mfa")

            menu.add_modax(
                _("Delete"), "user-delete", reverse("staff.user_delete", args=[obj.id]), title=_("Delete User")
            )

    class Update(
        StaffOnlyMixin, ModalFormMixin, ComponentFormMixin, ContextMenuMixin, ScopedUpdateMixin, SmartUpdateView
    ):
        ACTION_VERIFY = "verify"
        ACTION_UNVERIFY = "unverify"
        ACTION_DISABLE_MFA = "disable-mfa"

        class Form(forms.ModelForm):
            groups = forms.ModelMultipleChoiceField(
                widget=SelectMultipleWidget(attrs={"searchable": True}),
                queryset=Group.objects.all(),
                required=False,
            )

            class Meta:
                model = User
                fields = ("email", "first_name", "last_name", "groups")
                help_texts = {"new_password": _("You can reset the user's password by entering a new password here")}

        form_class = Form
        success_message = _("User updated successfully.")
        title = _("Update User")
        submit_button_name = _("Save")

        def post(self, request, *args, **kwargs):
            obj = self.get_object()
            self.previous_email = obj.email
            if "email" in request.POST:
                if obj.email != User.objects.normalize_email(request.POST["email"]):
                    obj.emailaddress_set.all().delete()

            if "action" in request.POST:
                action = request.POST["action"]

                if action == self.ACTION_VERIFY:
                    obj.set_verified(True)
                elif action == self.ACTION_UNVERIFY:
                    obj.set_verified(False)
                elif action == self.ACTION_DISABLE_MFA:
                    obj.disable_mfa()
                else:
                    return HttpResponseBadRequest()

                audit.record(f"user.staff_{action.replace('-', '_')}", user=obj)

                return HttpResponseRedirect(reverse("staff.user_read", args=[obj.id]))

            return super().post(request, *args, **kwargs)

        def post_save(self, obj):
            """
            Make sure our groups are up-to-date
            """
            if "groups" in self.form.cleaned_data:
                obj.groups.clear()
                for group in self.form.cleaned_data["groups"]:
                    obj.groups.add(group)

            changes = {"groups": sorted(g.name for g in obj.groups.all())}
            if obj.email != self.previous_email:
                changes["old_email"] = self.previous_email
                changes["new_email"] = obj.email

            audit.record("user.staff_updated", user=obj, **changes)
            return obj

    class Delete(StaffOnlyMixin, ModalFormMixin, SmartDeleteView):
        fields = ("id",)
        permission = "staff.user_update"
        submit_button_name = _("Delete")
        cancel_url = "@staff.user_list"

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["owned_orgs"] = self.get_object().get_owned_orgs()
            return context

        def post(self, request, *args, **kwargs):
            user = self.get_object()
            user.release(self.request.user)

            messages.info(request, self.derive_success_message())
            response = HttpResponse()
            response["X-Temba-Success"] = reverse("staff.user_list")
            return response

    class List(StaffOnlyMixin, SpaMixin, SmartListView):
        fields = ("email", "name", "date_joined", "2fa", "verified")
        ordering = ("-date_joined",)
        search_fields = ("email__icontains", "first_name__icontains", "last_name__icontains")
        filters = (
            ("all", _("All"), dict()),
            ("staff", _("Staff"), dict(is_staff=True)),
        )

        def get_filter(self):
            obj_filter = self.request.GET.get("filter", "all")
            for filter in self.filters:
                if filter[0] == obj_filter:
                    return filter

        def derive_menu_path(self):
            return f"/staff/users/{self.request.GET.get('filter', 'all')}"

        @csrf_exempt
        def dispatch(self, *args, **kwargs):
            return super().dispatch(*args, **kwargs)

        def derive_queryset(self, **kwargs):
            verified_email_qs = EmailAddress.objects.filter(verified=True)

            # agents' users can't log in, and are managed through their agents
            qs = super().derive_queryset(**kwargs).filter(is_active=True, is_agent=False)

            filter = self.get_filter()
            if filter:
                _, _, filter_kwargs = filter
                qs = qs.filter(**filter_kwargs)

            return qs.prefetch_related(
                Prefetch("emailaddress_set", queryset=verified_email_qs, to_attr="email_verified"),
                Prefetch("authenticator_set", queryset=Authenticator.objects.all()),
            )

        def get_context_data(self, **kwargs):
            context = super().get_context_data(**kwargs)
            context["filter"] = self.request.GET.get("filter", "all")
            context["filters"] = self.filters
            return context

        def get_2fa(self, obj):
            return _("✓") if obj.is_mfa_enabled else _("")

        def get_verified(self, obj):
            return _("✓") if obj.email_verified else _("")
