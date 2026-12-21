import itertools
import logging
import os
from abc import ABCMeta
from collections import defaultdict
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlparse

import pycountry
from django_valkey import get_valkey_connection
from packaging.version import InvalidVersion, Version
from timezone_field import TimeZoneField

from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import OpClass
from django.contrib.postgres.validators import ArrayMinLengthValidator
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.storage import default_storage
from django.core.validators import MaxValueValidator
from django.db import DEFAULT_DB_ALIAS, connection, connections, models, transaction
from django.db.models import Count, Exists, Prefetch, Q
from django.utils import timezone, translation
from django.utils.encoding import force_str
from django.utils.functional import cached_property
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from temba import mailroom
from temba.archives.models import Archive
from temba.locations.models import AdminBoundary
from temba.users.models import User
from temba.utils import audit, json, languages, on_transaction_commit
from temba.utils.dates import datetime_to_str
from temba.utils.email import EmailSender
from temba.utils.models import (
    CreatedByMixin,
    DeletedOnMixin,
    LegacyIDMixin,
    ModifiedByMixin,
    UUIDMixin,
    delete_in_batches,
)
from temba.utils.models.counts import BaseScopedCount
from temba.utils.text import generate_secret
from temba.utils.timezones import timezone_to_country_code
from temba.utils.uuid import is_uuid, uuid4

from .signals import org_status_changed

logger = logging.getLogger(__name__)


class DependencyMixin:
    """
    Utility mixin for models which can be flow dependencies
    """

    soft_dependent_types = {"flow"}

    def get_dependents(self):
        return {"flow": self.dependent_flows.filter(deleted_on=None)}

    @classmethod
    def annotate_usage(cls, queryset):
        return queryset.annotate(usage_count=Count("dependent_flows", distinct=True))

    def soft_delete(self, user):
        """
        Mark this dependency's flows as having issues, and then remove the dependencies
        """

        for dep_type, deps in self.get_dependents().items():
            if dep_type not in self.soft_dependent_types and deps.exists():
                raise AssertionError(f"can't delete {self} that still has {dep_type} dependents")

        self.dependent_flows.update(has_issues=True)
        self.dependent_flows.clear()


class IntegrationType(metaclass=ABCMeta):
    """
    IntegrationType is our abstract base type for third party integrations.
    """

    class Category(Enum):
        CHANNELS = 1
        EMAIL = 2
        AIRTIME = 3
        MONITORING = 4

    # the verbose name for this type
    name = None

    # the short code for this type (< 16 chars, lowercase)
    slug = None

    # the icon to show for this type
    icon = "icon-plug"

    # the category of features this integration provides
    category = None

    def is_available_to(self, user) -> bool:
        """
        Determines whether this integration type is available to the given user
        """
        return True

    def is_connected(self, org) -> bool:
        """
        Returns whether the given org is connected to this integration
        """

    def disconnect(self, org, user):
        """
        Disconnects this integration on the given org
        """

    def management_ui(self, org, formax):
        """
        Adds formax sections to provide a UI to manage this integration
        """

    def get_urls(self) -> list:
        """
        Returns the urls and views for this integration
        """

    @classmethod
    def get_all(cls, category: Category = None) -> list:
        """
        Returns all possible types with the given category
        """
        from .integrations import TYPES

        return [t for t in TYPES.values() if not category or t.category == category]


class OrgRole(Enum):
    ADMINISTRATOR = ("A", _("Administrator"), _("Administrators"), "Administrators", "msgs.msg_inbox")
    EDITOR = ("E", _("Editor"), _("Editors"), "Editors", "msgs.msg_inbox")
    OPERATOR = ("T", _("Operator"), _("Operators"), "Operators", "tickets.ticket_list")

    def __init__(self, code: str, display: str, display_plural: str, group_name: str, start_view: str):
        self.code = code
        self.display = display
        self.display_plural = display_plural
        self.group_name = group_name
        self.start_view = start_view

    @classmethod
    def from_code(cls, code: str):
        for role in cls:
            if role.code == code:
                return role
        return None

    @classmethod
    def from_group(cls, group: Group):
        for role in cls:
            if role.group == group:
                return role
        return None

    @cached_property
    def group(self):
        """
        The auth group which defines the permissions for this role
        """
        return Group.objects.get(name=self.group_name)

    @cached_property
    def permissions(self) -> set:
        perms = self.group.permissions.select_related("content_type")
        return {f"{p.content_type.app_label}.{p.codename}" for p in perms}

    @cached_property
    def api_permissions(self) -> set:
        return set(settings.API_PERMISSIONS.get(self.group_name, ()))

    @classmethod
    def choices(cls):
        return [(r.code, r.display) for r in cls]

    def has_perm(self, permission: str) -> bool:
        """
        Returns whether this role has the given permission
        """
        return permission in self.permissions

    def has_api_perm(self, permission: str) -> bool:
        """
        Returns whether this role has the given permission in the context of an API request.
        """
        return self.has_perm(permission) or permission in self.api_permissions


class Org(LegacyIDMixin, CreatedByMixin, ModifiedByMixin, DeletedOnMixin):
    """
    An Org can have several users and is the main component that holds all Flows, Messages, Contacts, etc.

    Users will create new Org for Flows that should be kept separate (say for distinct projects), or for
    each country where they are deploying messaging applications.
    """

    DATE_FORMAT_DAY_FIRST = "D"
    DATE_FORMAT_MONTH_FIRST = "M"
    DATE_FORMAT_YEAR_FIRST = "Y"
    DATE_FORMAT_CHOICES = (
        (DATE_FORMAT_DAY_FIRST, "DD-MM-YYYY"),
        (DATE_FORMAT_MONTH_FIRST, "MM-DD-YYYY"),
        (DATE_FORMAT_YEAR_FIRST, "YYYY-MM-DD"),
    )
    DATE_FORMATS_PYTHON = {
        DATE_FORMAT_DAY_FIRST: "%d-%m-%Y",
        DATE_FORMAT_MONTH_FIRST: "%m-%d-%Y",
        DATE_FORMAT_YEAR_FIRST: "%Y-%m-%d",
    }
    DATE_FORMATS_ENGINE = {
        DATE_FORMAT_DAY_FIRST: "DD-MM-YYYY",
        DATE_FORMAT_MONTH_FIRST: "MM-DD-YYYY",
        DATE_FORMAT_YEAR_FIRST: "YYYY-MM-DD",
    }

    COLLATION_DEFAULT = "default"
    COLLATION_CONFUSABLES = "confusables"
    COLLATION_ARABIC_VARIANTS = "arabic_variants"
    COLLATION_CHOICES = (
        (COLLATION_DEFAULT, _("Case insensitive (e.g. A = a)")),
        (COLLATION_CONFUSABLES, _("Visually similiar characters (e.g. 𝓐 = A = a = ⍺)")),
        (COLLATION_ARABIC_VARIANTS, _("Arabic, Farsi and Pashto equivalents (e.g. ي = ی = ۍ)")),
    )

    CONFIG_VERIFIED = "verified"
    CONFIG_REQUIRE_MFA = "require_mfa"
    CONFIG_TWILIO_SID = "ACCOUNT_SID"
    CONFIG_TWILIO_TOKEN = "ACCOUNT_TOKEN"
    CONFIG_VONAGE_KEY = "NEXMO_KEY"
    CONFIG_VONAGE_SECRET = "NEXMO_SECRET"

    EARLIEST_IMPORT_VERSION = "3"
    CURRENT_EXPORT_VERSION = "13"

    FEATURE_USERS = "users"  # can invite users to this org
    FEATURE_NEW_ORGS = "new_orgs"  # can create new workspace with same login
    FEATURE_CHILD_ORGS = "child_orgs"  # can create child workspaces of this org
    FEATURE_TEAMS = "teams"  # can create teams to organize operator users
    FEATURE_PROMETHEUS = "prometheus"  # can create a prometheus token to access metrics
    FEATURE_SHARED_CHANNELS = "shared_channels"  # can share channels between orgs
    FEATURE_AGENTS = "agents"  # can create AI agents to handle contact conversations
    FEATURE_UNRESTRICTED_WEBHOOKS = "unrestricted_webhooks"  # can call webhooks to otherwise blocked domains
    FEATURE_TICKET_TRIGGERS = "ticket_triggers"  # triggers still fire for contacts with open tickets
    FEATURE_SHARED_EMAIL = "shared_email"  # flows can send email using the shared email service
    FEATURES_CHOICES = (
        (FEATURE_USERS, _("Users")),
        (FEATURE_NEW_ORGS, _("New Orgs")),
        (FEATURE_CHILD_ORGS, _("Child Orgs")),
        (FEATURE_TEAMS, _("Teams")),
        (FEATURE_PROMETHEUS, _("Prometheus")),
        (FEATURE_SHARED_CHANNELS, _("Shared Channels")),
        (FEATURE_AGENTS, _("Agents")),
        (FEATURE_UNRESTRICTED_WEBHOOKS, _("Unrestricted Webhooks")),
        (FEATURE_TICKET_TRIGGERS, _("Ticket Triggers")),
        (FEATURE_SHARED_EMAIL, _("Shared Email")),
    )

    LIMIT_AGENTS = "agents"
    LIMIT_CHANNELS = "channels"
    LIMIT_CONTACTS = "contacts"
    LIMIT_FIELDS = "fields"
    LIMIT_FLOWS = "flows"
    LIMIT_GLOBALS = "globals"
    LIMIT_GROUPS = "groups"
    LIMIT_KNOWLEDGE = "knowledge"
    LIMIT_LABELS = "labels"
    LIMIT_LLMS = "llms"
    LIMIT_TOPICS = "topics"
    LIMIT_TEAMS = "teams"
    LIMIT_TRIGGERS = "triggers"

    # restricted orgs can't start sends from the UI or API but automated processing continues, whereas suspended orgs
    # also can't send any messages, automated or not, or make changes via the API
    STATUS_ACTIVE = "A"
    STATUS_RESTRICTED = "R"
    STATUS_SUSPENDED = "S"
    STATUS_CHOICES = ((STATUS_ACTIVE, "Active"), (STATUS_RESTRICTED, "Restricted"), (STATUS_SUSPENDED, "Suspended"))

    RESTRICTED_BILLING = "B"
    RESTRICTED_LIMITS = "L"
    RESTRICTED_STAFF = "S"
    RESTRICTED_FLAGGED = "F"
    RESTRICTED_PARENT = "P"
    RESTRICTED_CHOICES = (
        (RESTRICTED_BILLING, "Billing"),
        (RESTRICTED_LIMITS, "Limits"),
        (RESTRICTED_STAFF, "Staff"),
        (RESTRICTED_FLAGGED, "Flagged"),
        (RESTRICTED_PARENT, "Parent"),
    )

    # restrictions for these reasons are about the account, which children share with their parent, getting the parent
    # reason instead
    CASCADING_REASONS = (RESTRICTED_BILLING, RESTRICTED_LIMITS)

    DELETE_DELAY_DAYS = 7  # how many days after soft deleting that an org is deleted
    OUTBOX_WARNING_THRESHOLD = 10_000

    BLOCKER_SUSPENDED = _(
        "Sorry, your workspace is currently suspended. To re-enable starting flows and sending messages, please "
        "contact support."
    )
    BLOCKER_RESTRICTED = _(
        "Sorry, your workspace is currently restricted. To re-enable starting flows and sending messages, please "
        "contact support."
    )
    BLOCKER_FLAGGED = _(
        "Sorry, your workspace is currently flagged. To re-enable starting flows and sending messages, please "
        "contact support."
    )

    uuid = models.UUIDField(unique=True, default=uuid4)
    name = models.CharField(verbose_name=_("Name"), max_length=128)
    parent = models.ForeignKey("orgs.Org", on_delete=models.PROTECT, null=True, related_name="children")
    users = models.ManyToManyField(settings.AUTH_USER_MODEL, through="OrgMembership", related_name="orgs")

    # auth groups whose members have the administrator role in this org without needing a membership
    admin_groups = models.ManyToManyField(Group, related_name="admin_orgs")

    language = models.CharField(
        verbose_name=_("Default Language"),
        max_length=64,
        null=True,
        choices=settings.LANGUAGES,
        default=settings.DEFAULT_LANGUAGE,
        help_text=_("Default website language for new users."),
    )

    # environment for flows and messages
    timezone = TimeZoneField(verbose_name=_("Timezone"))
    date_format = models.CharField(
        verbose_name=_("Date Format"),
        max_length=1,
        choices=DATE_FORMAT_CHOICES,
        default=DATE_FORMAT_DAY_FIRST,
        help_text=_("Default formatting and parsing of dates in flows and messages."),
    )
    root_location = models.ForeignKey("locations.AdminBoundary", null=True, on_delete=models.PROTECT, related_name="+")
    flow_languages = ArrayField(models.CharField(max_length=3), default=list, validators=[ArrayMinLengthValidator(1)])
    input_collation = models.CharField(max_length=32, choices=COLLATION_CHOICES, default=COLLATION_DEFAULT)
    flow_smtp = models.CharField(null=True)  # e.g. smtp://...
    prometheus_token = models.CharField(null=True, max_length=40)

    # how long open tickets can go without activity before being closed automatically, zero to never close them
    max_ticket_idle_days = models.PositiveIntegerField(default=30, validators=[MaxValueValidator(30)])

    config = models.JSONField(default=dict)
    slug = models.SlugField(
        verbose_name=_("Slug"),
        max_length=255,
        null=True,
        blank=True,
        unique=True,
        error_messages=dict(unique=_("This slug is not available")),
    )

    features = ArrayField(models.CharField(max_length=32), default=list)
    limits = models.JSONField(default=dict)
    api_rates = models.JSONField(default=dict)

    is_anon = models.BooleanField(
        default=False, help_text=_("Whether this organization anonymizes the phone numbers of contacts within it")
    )
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    status_reason = models.CharField(max_length=1, choices=RESTRICTED_CHOICES, null=True)
    status_changed_on = models.DateTimeField(null=True)
    suspends_on = models.DateTimeField(null=True)  # when a restricted org will be suspended
    deletes_on = models.DateTimeField(null=True)  # when a suspended org will be deleted
    is_internal = models.BooleanField(default=False)

    purged_on = models.DateTimeField(null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._membership_cache = {}
        self._group_admin_cache = {}

    @classmethod
    def get_unique_slug(cls, name):
        slug = slugify(name)

        unique_slug = slug
        if unique_slug:
            existing = Org.objects.filter(slug=unique_slug).exists()
            count = 2
            while existing:
                unique_slug = "%s-%d" % (slug, count)
                existing = Org.objects.filter(slug=unique_slug).exists()
                count += 1

            return unique_slug

    @classmethod
    def create(cls, user, name: str, tz):
        """
        Creates a new workspace.
        """

        is_us = timezone_to_country_code(tz) == "US"
        date_format = Org.DATE_FORMAT_MONTH_FIRST if is_us else cls.DATE_FORMAT_DAY_FIRST

        # use default user language as default flow language too
        default_flow_language = languages.alpha2_to_alpha3(settings.DEFAULT_LANGUAGE)
        flow_languages = [default_flow_language] if default_flow_language else ["eng"]

        org = Org.objects.create(
            name=name,
            timezone=tz,
            date_format=date_format,
            language=settings.DEFAULT_LANGUAGE,
            flow_languages=flow_languages,
            slug=cls.get_unique_slug(name),
            created_by=user,
            modified_by=user,
        )

        org.add_user(user, OrgRole.ADMINISTRATOR)
        org.initialize()
        return org

    def create_new(self, user, name: str, tz, *, as_child: bool):
        """
        Creates a new workspace copying settings from this workspace.
        """

        if as_child:
            assert Org.FEATURE_CHILD_ORGS in self.features, "only orgs with this feature enabled can create child orgs"
            assert not self.is_child, "child orgs can't create children"
            assert self.status == Org.STATUS_ACTIVE, "restricted or suspended orgs can't create children"
        else:
            assert Org.FEATURE_NEW_ORGS in self.features, "only orgs with this feature enabled can create new orgs"

        org = Org.objects.create(
            name=name,
            timezone=tz,
            date_format=self.date_format,
            language=self.language,
            flow_languages=self.flow_languages,
            parent=self if as_child else None,
            slug=self.get_unique_slug(name),
            created_by=user,
            modified_by=user,
        )

        org.add_user(user, OrgRole.ADMINISTRATOR)
        org.initialize()
        return org

    @property
    def is_child(self) -> bool:
        return bool(self.parent_id)

    @property
    def has_flow_email(self) -> bool:
        """
        Whether flows can send email at all: with SMTP settings of our own or our parent's, or the shared email service
        """
        return bool(
            self.flow_smtp or (self.is_child and self.parent.flow_smtp) or Org.FEATURE_SHARED_EMAIL in self.features
        )

    @property
    def is_verified(self):
        """
        A verified org is not subject to automatic flagging for suspicious activity
        """
        return self.config.get(Org.CONFIG_VERIFIED, False)

    @cached_property
    def branding(self):
        return self.get_brand()

    def get_brand(self):
        return settings.BRAND

    def get_brand_domain(self):
        return self.branding["domain"]

    def get_integrations(self, category: IntegrationType.Category) -> list:
        """
        Returns the connected integrations on this org of the given category
        """

        return [t for t in IntegrationType.get_all(category) if t.is_connected(self)]

    def get_limit(self, limit_type) -> int:
        return int(self.limits.get(limit_type, settings.ORG_LIMIT_DEFAULTS.get(limit_type)))

    @property
    def send_blocker(self):
        """
        Gets the reason, if any, that users can't start flows or send messages in this org
        """
        if self.status == Org.STATUS_SUSPENDED:
            return Org.BLOCKER_SUSPENDED
        elif self.is_flagged:
            return Org.BLOCKER_FLAGGED
        elif self.status == Org.STATUS_RESTRICTED:
            return Org.BLOCKER_RESTRICTED
        return None

    @property
    def write_blocker(self):
        """
        Gets the reason, if any, that users can't make changes in this org via the API. Unlike sends, restricted orgs
        can still make changes, since they feed automation which keeps running.
        """
        if self.status == Org.STATUS_SUSPENDED:
            return Org.BLOCKER_SUSPENDED
        return None

    @property
    def import_blocker(self):
        """
        Gets the reason, if any, that users can't import contacts into this org. Like other changes they're allowed in
        restricted orgs, except flagged ones, since imports are how suspicious activity gets an org flagged.
        """
        if self.is_flagged:
            return Org.BLOCKER_FLAGGED
        return self.write_blocker

    @property
    def is_flagged(self) -> bool:
        return self.status == Org.STATUS_RESTRICTED and self.status_reason == Org.RESTRICTED_FLAGGED

    def restrict(self, reason: str, *, suspends_on=None):
        """
        Restricts this org, unless already restricted or suspended - except that being flagged replaces a billing or
        limits restriction, which can be worked out again once the flag is lifted. If given a time, it will be
        suspended then unless the restriction is lifted first.
        """
        assert not (self.is_child and reason in Org.CASCADING_REASONS), "children share their parent's account"
        assert reason != Org.RESTRICTED_PARENT, "only given to children by their parent"

        replaces = (
            reason == Org.RESTRICTED_FLAGGED
            and self.status == Org.STATUS_RESTRICTED
            and self.status_reason in (*Org.CASCADING_REASONS, Org.RESTRICTED_PARENT)
        )

        if self.status == Org.STATUS_ACTIVE or replaces:
            self._set_status(Org.STATUS_RESTRICTED, reason=reason, suspends_on=suspends_on)

    def suspend(self, reason: str = None):
        """
        Suspends this org. Unless given a reason, it keeps the reason it was restricted for.
        """
        from temba.channels.models import Channel
        from temba.channels.tasks import interrupt_channel_task
        from temba.msgs.models import Msg

        if self.status != Org.STATUS_SUSPENDED:
            self._set_status(Org.STATUS_SUSPENDED, reason=reason or self.status_reason)

            # interrupt the channels of this org and any children suspended with it, so that messages waiting to be sent
            # are failed rather than left in the outbox - once the suspension is committed, and delayed so that
            # mailroom's assets cache sees it
            suspended_children = Q(
                org__parent=self, org__status=Org.STATUS_SUSPENDED, org__status_reason=Org.RESTRICTED_PARENT
            )
            channel_ids = list(
                Channel.objects.filter(Q(org=self) | suspended_children, deleted_on=None).values_list("id", flat=True)
            )

            def interrupt_channels():
                for channel_id in channel_ids:
                    interrupt_channel_task.apply_async((channel_id,), {"reason": Msg.FAILED_SUSPENDED}, countdown=5)

            transaction.on_commit(interrupt_channels)

    def schedule_deletion(self, deletes_on):
        """
        Schedules this suspended org to be deleted at the given time unless it stops being suspended first. Deleting
        an org deletes all of its children, so it won't be deleted while any of them aren't suspended.
        """
        assert self.status == Org.STATUS_SUSPENDED, "only suspended orgs can be scheduled for deletion"

        self.deletes_on = deletes_on
        self.modified_on = timezone.now()
        self.save(update_fields=("deletes_on", "modified_on"))

    def reactivate(self):
        """
        Lifts any restriction or suspension of this org, except that a child goes back to sharing any billing or limits
        restriction or suspension of its parent.
        """
        status, reason, suspends_on = Org.STATUS_ACTIVE, None, None
        if self.is_child and self.parent.status_cascades:
            status, reason, suspends_on = self.parent.status, Org.RESTRICTED_PARENT, self.parent.suspends_on

        if (self.status, self.status_reason) != (status, reason):
            self._set_status(status, reason=reason, suspends_on=suspends_on)

    @property
    def status_cascades(self) -> bool:
        return self.status != Org.STATUS_ACTIVE and self.status_reason in Org.CASCADING_REASONS

    def _set_status(self, status: str, *, reason: str = None, suspends_on=None):
        from temba.schedules.models import Schedule

        was_suspended = self.status == Org.STATUS_SUSPENDED
        now = timezone.now()
        changes = dict(
            status=status,
            status_reason=reason,
            status_changed_on=now,
            suspends_on=suspends_on,
            deletes_on=None,
            modified_on=now,
        )

        for name, value in changes.items():
            setattr(self, name, value)
        self.save(update_fields=changes.keys())

        # children share a billing or limits restriction or suspension, with the parent reason, and only lose it once
        # this org is active again, but anything else applies to them individually and is left alone
        changed_children = []
        if self.status_cascades or status == Org.STATUS_ACTIVE:
            child_changes = changes | dict(status_reason=Org.RESTRICTED_PARENT if self.status_cascades else None)
            inheriting = Q(status=Org.STATUS_ACTIVE) | Q(status_reason=Org.RESTRICTED_PARENT)
            unchanged = Q(status=status, status_reason=child_changes["status_reason"])
            children = self.children.filter(inheriting, deleted_on=None).exclude(unchanged)

            # locked so that a child flagged or restricted by staff meanwhile isn't overwritten
            with transaction.atomic(savepoint=False):
                changed_children = list(children.select_for_update().order_by("id"))
                if changed_children:
                    Org.objects.filter(id__in=[c.id for c in changed_children]).update(**child_changes)

        # schedules of suspended orgs are paused rather than skipped when due, so they don't fill up the index of due
        # schedules, and resumed once they stop being suspended (children still hold their previous status here)
        if status == Org.STATUS_SUSPENDED:
            Schedule.pause_for_orgs([self.id] + [c.id for c in changed_children])
        else:
            unsuspended = [self] if was_suspended else []
            unsuspended += [c for c in changed_children if c.status == Org.STATUS_SUSPENDED]
            if unsuspended:
                Schedule.resume_for_orgs([o.id for o in unsuspended])

        org_status_changed.send(sender=Org, org=self, status=status)

        for child in changed_children:
            for name, value in child_changes.items():
                setattr(child, name, value)
            child.parent = self
            org_status_changed.send(sender=Org, org=child, status=status)

    def flag(self):
        """
        Restricts this org for suspicious activity
        """
        self.restrict(Org.RESTRICTED_FLAGGED)

    def unflag(self):
        """
        Lifts a restriction of this org for suspicious activity
        """
        if self.is_flagged:
            self.reactivate()

    def verify(self):
        """
        Unflags this org and marks it as verified so it won't be flagged automatically in future
        """
        self.unflag()
        self.config[Org.CONFIG_VERIFIED] = True
        self.save(update_fields=("config", "modified_on"))

    def import_app(self, export_json, user, site=None):
        """
        Imports previously exported JSON, raising a ValidationError listing every problem if it can't be imported
        """

        from temba.campaigns.models import Campaign
        from temba.contacts.models import ContactField, ContactGroup
        from temba.flows.models import Flow
        from temba.triggers.models import Trigger

        export_json = self.clean_import(export_json, site=site)
        same_site = self._is_same_site_import(export_json, site)

        export_fields = export_json.get("fields", [])
        export_groups = export_json.get("groups", [])
        export_campaigns = export_json.get("campaigns", [])
        export_triggers = export_json.get("triggers", [])

        dependency_mapping = {}  # dependency UUIDs in import => new UUIDs

        with transaction.atomic():
            ContactField.import_fields(self, user, export_fields)
            ContactGroup.import_groups(self, user, export_groups, dependency_mapping)

            new_flows = Flow.import_flows(self, user, export_json, dependency_mapping, same_site)

            # these depend on flows so are imported last
            new_campaigns = Campaign.import_campaigns(self, user, export_campaigns, same_site)
            Trigger.import_triggers(self, user, export_triggers, same_site)

        # queue mailroom tasks to schedule campaign events
        for campaign in new_campaigns:
            if not campaign.is_archived:
                campaign.schedule_async()

        # with all the flows and dependencies committed, we can now have mailroom do full validation
        for flow in new_flows:
            info = mailroom.get_client().flow_inspect(self, flow.get_definition(), is_import=True)
            flow.has_issues = len(info["issues"]) > 0
            flow.save(update_fields=("has_issues",))

    @staticmethod
    def _is_same_site_import(import_def: dict, site) -> bool:
        export_site = import_def.get("site")
        return bool(export_site and site and urlparse(export_site).netloc == urlparse(site).netloc)

    def clean_import(self, import_def, *, site=None, deep: bool = True) -> dict:
        """
        Validates everything in an import before any of it is imported, raising a ValidationError that lists every
        problem found. Returns the import migrated to the current version. Checks which need mailroom, and legacy
        files which can only be checked once migrated, are skipped unless deep is set.
        """

        from temba.campaigns.models import Campaign
        from temba.contacts.models import ContactField, ContactGroup
        from temba.flows.models import Flow
        from temba.triggers.models import Trigger

        if not isinstance(import_def, dict):
            raise ValidationError(_("This file is not a valid flow definition file."))

        try:
            version = Version(str(import_def["version"]))
        except KeyError, InvalidVersion:
            raise ValidationError(_("This file is not a valid flow definition file."))

        if version < Version(Org.EARLIEST_IMPORT_VERSION):
            raise ValidationError(_("This file is no longer valid. Please export a new version and try again."))
        if version > Version(Org.CURRENT_EXPORT_VERSION):
            raise ValidationError(_("This file is from a newer version and can't be imported."))

        sections = (
            ("fields", ContactField),
            ("groups", ContactGroup),
            ("flows", Flow),
            ("campaigns", Campaign),
            ("triggers", Trigger),
        )

        # without the expected structure we can't check anything else
        errors = []
        for section, _model in sections:
            items = import_def.get(section, [])
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                errors.append(
                    ValidationError(
                        _('The "%(section)s" section of this file is invalid.'), params={"section": section}
                    )
                )
        if errors:
            raise ValidationError(errors)

        if version < Version(Flow.FINAL_LEGACY_VERSION):
            if not deep:
                return import_def

            import_def = Flow.migrate_legacy_export(
                self, import_def, self._is_same_site_import(import_def, site), version
            )

        # ignore scheduled triggers as they're missing their schedules, and removed trigger types
        import_def["triggers"] = [
            t for t in import_def.get("triggers", []) if t.get("trigger_type") not in ("S", "I", "O")
        ]

        context = ImportContext(self, import_def, deep=deep)

        for section, model in sections:
            for item_def in import_def.get(section, []):
                errors.extend(model.validate_import_def(item_def, context))

        if errors:
            raise ValidationError(errors)

        return import_def

    @classmethod
    def export_definitions(cls, site_link, components, include_fields=True, include_groups=True):
        from temba.campaigns.models import Campaign
        from temba.flows.models import Flow
        from temba.triggers.models import Trigger

        exported_flows = []
        exported_campaigns = []
        exported_triggers = []

        # users can't choose which fields/groups to export - we just include all the dependencies
        fields = set()
        groups = set()

        for component in components:
            if isinstance(component, Flow):
                component.ensure_current_version()  # only export current versions
                exported_flows.append(component.get_definition())

                if include_groups:
                    groups.update(component.group_dependencies.all())
                if include_fields:
                    fields.update(component.field_dependencies.all())

            elif isinstance(component, Campaign):
                exported_campaigns.append(component.as_export_def())

                if include_groups:
                    groups.add(component.group)
                if include_fields:
                    for event in component.events.all():
                        if not event.relative_to.is_system:
                            fields.add(event.relative_to)

            elif isinstance(component, Trigger):
                if component.type.exportable:
                    exported_triggers.append(component.as_export_def())
                    if include_groups:
                        groups.update(component.groups.all())

        return {
            "version": Org.CURRENT_EXPORT_VERSION,
            "site": site_link,
            "flows": exported_flows,
            "campaigns": exported_campaigns,
            "triggers": exported_triggers,
            "fields": [f.as_export_def() for f in sorted(fields, key=lambda f: f.key)],
            "groups": [g.as_export_def() for g in sorted(groups, key=lambda g: g.name)],
        }

    def supports_ivr(self):
        return self.get_call_channel() or self.get_answer_channel()

    def is_outbox_full(self) -> bool:
        from temba.msgs.models import MsgFolder

        return MsgFolder.OUTBOX.get_count(self) >= 1_000_000

    def get_estimated_send_time(self, msg_count):
        """
        Estimates the time it will take to send the given number of messages
        """
        from temba.channels.models import Channel, ChannelTally

        channels = list(self.channels.filter(deleted_on=None))
        channel_counts = {}
        today = timezone.now().date()
        total_count = 0

        daily_totals = ChannelTally.get_daily_totals_by_channel(
            channels,
            [Channel.TALLY_TEXT_IN, Channel.TALLY_TEXT_OUT],
            today - timedelta(days=30),
            today + timedelta(days=1),
        )
        counts_by_channel = defaultdict(int)
        for (channel_id, _day, _scope), count in daily_totals.items():
            counts_by_channel[channel_id] += count

        for channel in channels:
            channel_count = counts_by_channel[channel.id]
            total_count += channel_count
            channel_counts[channel.uuid] = {"count": channel_count, "tps": channel.tps}

        # balance all channels equally if we have nothing to go on
        if not total_count:
            for channel_uuid in channel_counts:
                channel_counts[channel_uuid]["count"] = 1
            total_count = len(channel_counts)

        # calculate pct of messages that will go to each channel
        for channel_uuid, channel_count in channel_counts.items():
            pct = channel_count["count"] / total_count
            channel_counts[channel_uuid]["time"] = pct * msg_count / channel_count["tps"]

        longest_time = 0
        if channel_counts:
            longest_time = max(
                [channel_count["time"] if "time" in channel_count else 0 for channel_count in channel_counts.values()]
            )

        return timedelta(seconds=longest_time)

    def get_channel(self, role: str, scheme: str):
        """
        Gets a channel for this org which supports the given role and scheme
        """

        channels = self.channels.filter(deleted_on=None, role__contains=role).order_by("-id")

        if scheme is not None:
            channels = channels.filter(schemes__contains=[scheme])

        return channels.first()

    def get_send_channel(self, scheme=None):
        from temba.channels.models import Channel

        return self.get_channel(Channel.ROLE_SEND, scheme=scheme)

    def get_receive_channel(self, scheme=None):
        from temba.channels.models import Channel

        return self.get_channel(Channel.ROLE_RECEIVE, scheme=scheme)

    def get_call_channel(self):
        from temba.channels.models import Channel
        from temba.contacts.models import URN

        return self.get_channel(Channel.ROLE_CALL, scheme=URN.TEL_SCHEME)

    def get_answer_channel(self):
        from temba.channels.models import Channel
        from temba.contacts.models import URN

        return self.get_channel(Channel.ROLE_ANSWER, scheme=URN.TEL_SCHEME)

    def get_schemes(self, role):
        """
        Gets all URN schemes which this org has org has channels configured for
        """
        cache_attr = "__schemes__%s" % role
        if hasattr(self, cache_attr):
            return getattr(self, cache_attr)

        schemes = set()
        for channel in self.channels.filter(deleted_on=None, role__contains=role):
            for scheme in channel.schemes:
                schemes.add(scheme)

        setattr(self, cache_attr, schemes)
        return schemes

    @cached_property
    def active_contacts_group(self):
        from temba.contacts.models import ContactGroup

        return self.groups.get(group_type=ContactGroup.TYPE_DB_ACTIVE)

    def get_contact_count(self) -> int:
        from temba.contacts.models import Contact

        return sum(Contact.get_status_counts(self).values())

    @cached_property
    def default_topic(self):
        return self.topics.get(is_default=True)

    @cached_property
    def default_team(self):
        return self.teams.get(is_default=True)

    def get_resthooks(self):
        """
        Returns the resthooks configured on this Org
        """
        return self.resthooks.filter(deleted_on=None).order_by("slug")

    @classmethod
    def get_possible_countries(cls):
        return AdminBoundary.objects.filter(level=0).order_by("name")

    @property
    def default_country_code(self) -> str:
        """
        Gets the default country as a 2-digit country code, e.g. RW, US
        """

        return self.default_country.alpha_2 if self.default_country else ""

    @cached_property
    def default_country(self):
        """
        Gets the default country as a pycountry country for this org
        """

        # first try the root location boundary field
        if self.root_location:
            if country := pycountry.countries.get(name=self.root_location.name):
                return country

        # next up try timezone
        if code := timezone_to_country_code(self.timezone):
            if country := pycountry.countries.get(alpha_2=code):
                return country

        # if that didn't work (not all timezones have a country) look for channels with countries
        codes = (
            self.channels.filter(deleted_on=None)
            .exclude(country=None)
            .order_by("country")
            .distinct("country")
            .values_list("country", flat=True)
        )
        if len(codes) == 1:
            if country := pycountry.countries.get(alpha_2=codes[0]):
                return country

        return None

    def set_flow_languages(self, user, codes: list):
        """
        Sets languages used in flows for this org, creating and deleting language objects as necessary
        """

        assert len(codes), "must specify at least one language"
        assert all([languages.get_name(c) for c in codes]), "not a valid or allowed language"
        assert len(set(codes)) == len(codes), "language code list contains duplicates"

        self.flow_languages = codes
        self.modified_by = user
        self.save(update_fields=("flow_languages", "modified_by", "modified_on"))

    def get_datetime_formats(self, *, seconds=False):
        date_format = Org.DATE_FORMATS_PYTHON.get(self.date_format)
        time_format = "%H:%M:%S" if seconds else "%H:%M"
        datetime_format = f"{date_format} {time_format}"
        return date_format, datetime_format

    def format_datetime(self, d, *, show_time=True, seconds=False):
        """
        Formats a datetime with or without time using this org's date format
        """
        formats = self.get_datetime_formats(seconds=seconds)
        format = formats[1] if show_time else formats[0]

        try:
            date_str = datetime_to_str(d, format, self.timezone)
        except OverflowError:
            date_str = ""
        return date_str

    def get_users(self, *, roles: list = None):
        """
        Gets users in this org, filtered by role or permission.
        """
        qs = self.users.filter(is_active=True)

        if roles is not None:
            qs = qs.filter(orgmembership__org=self, orgmembership__role_code__in=[r.code for r in roles])

        return qs

    def get_admins(self):
        """
        Convenience method for getting all org administrators, excluding system users
        """
        return self.get_users(roles=[OrgRole.ADMINISTRATOR]).exclude(is_system=True)

    def has_user(self, user: User) -> bool:
        """
        Returns whether the given user has a role in this org (only explicit roles, so doesn't include staff)
        """
        return self.users.filter(id=user.id).exists()

    def add_user(self, user: User, role: OrgRole, *, team=None, can_assign=True, can_reply_non_own=True):
        """
        Adds the given user to this org with the given role
        """

        assert role in OrgRole, f"invalid role: {role}"
        assert role == OrgRole.OPERATOR or not team, "only operator users can be assigned to a team"
        assert not team or team.org == self, "team must belong to this org"

        previous = OrgMembership.objects.filter(org=self, user=user).first()
        if previous:  # remove user from any existing roles
            self._remove_user(user)

        if role == OrgRole.OPERATOR and not team:
            team = self.default_team

        self._membership_cache[user] = OrgMembership.objects.create(
            org=self,
            user=user,
            role_code=role.code,
            team=team,
            can_assign=can_assign,
            can_reply_non_own=can_reply_non_own,
        )

        if not previous:
            audit.record("workspace.member_added", user=user, org=self, role=role.code)
        elif previous.role_code != role.code:
            audit.record(
                "workspace.member_role_changed", user=user, org=self, role=role.code, previous_role=previous.role_code
            )
        else:  # only the team or permissions changed
            audit.record(
                "workspace.member_updated",
                user=user,
                org=self,
                role=role.code,
                team=str(team.uuid) if team else None,
                can_assign=can_assign,
                can_reply_non_own=can_reply_non_own,
            )

    def remove_user(self, user: User):
        """
        Removes the given user from this org by removing them from any roles
        """
        self._remove_user(user)

        audit.record("workspace.member_removed", user=user, org=self)

    def _remove_user(self, user: User):
        self.users.remove(user)
        if user in self._membership_cache:
            del self._membership_cache[user]

    def get_owner(self) -> User:
        # look thru roles in order for the first added user
        for role in OrgRole:
            if user := self.users.filter(orgmembership__role_code=role.code).order_by("id").first():
                return user

        # default to user that created this org (converting to our User proxy model)
        return User.objects.get(id=self.created_by_id)

    def get_membership(self, user: User, *, explicit_only: bool = False):
        """
        Gets the membership of the given user in this org (if any). Members of the org's admin groups get an unsaved
        administrator membership which takes precedence over any explicit membership, unless explicit_only is set for
        places that need the actual membership record.
        """

        def get():
            # fetch the membership along with whether the user is in one of our admin groups so we can cache that too
            # without an extra query
            in_admin_group = Exists(self.admin_groups.filter(user=user))
            membership = (
                OrgMembership.objects.filter(org=self, user=user).annotate(user_in_admin_group=in_admin_group).first()
            )
            if membership:
                self._group_admin_cache[user] = membership.user_in_admin_group
            return membership

        if user not in self._membership_cache:
            self._membership_cache[user] = get()

        if not explicit_only and self.has_group_admin(user):
            return OrgMembership(org=self, user=user, role_code=OrgRole.ADMINISTRATOR.code)

        return self._membership_cache[user]

    @property
    def require_mfa(self) -> bool:
        """
        Whether users need two-factor authentication on their account to access this org.
        """

        return self.config.get(Org.CONFIG_REQUIRE_MFA, False)

    def needs_mfa(self, user: User, request) -> bool:
        """
        Returns whether the given user has to enable two-factor authentication before they can access this org with the
        given request. Users who can only login with SSO, and did, are left to their identity provider.
        """

        return self.require_mfa and not user.is_mfa_enabled and not user.is_sso_session(request)

    def has_group_admin(self, user: User) -> bool:
        """
        Returns whether the given user is an administrator of this org via one of its admin groups.
        """

        if user not in self._group_admin_cache:
            self._group_admin_cache[user] = self.admin_groups.filter(user=user).exists()
        return self._group_admin_cache[user]

    def get_user_role(self, user: User):
        """
        Gets the role of the given user in this org (if any). Members of the org's admin groups always have the
        administrator role regardless of any explicit membership.
        """

        membership = self.get_membership(user)
        return membership.role if membership else None

    def create_sample_flows(self, api_url):
        # use the static finders so that a deployment's static dirs can override the samples
        filename = finders.find("examples/sample_flows.json")
        assert filename, "unable to find examples/sample_flows.json in static files"

        with open(filename, "r") as example_file:
            samples = example_file.read()

        user = self.get_admins().first()
        if user:
            # some some substitutions
            samples = samples.replace("{{EMAIL}}", user.email).replace("{{API_URL}}", api_url)

            try:
                self.import_app(json.loads(samples), user)
            except Exception as e:  # pragma: needs cover
                logger.error(
                    f"Failed creating sample flows: {str(e)}",
                    exc_info=True,
                    extra=dict(definition=json.loads(samples)),
                )

    def generate_dependency_graph(self, include_campaigns=True, include_triggers=False, include_archived=False):
        """
        Generates a dict of all exportable flows and campaigns for this org with each object's immediate dependencies
        """
        from temba.campaigns.models import Campaign, CampaignEvent
        from temba.contacts.models import ContactField, ContactGroup
        from temba.flows.models import Flow

        campaign_prefetches = (
            Prefetch(
                "events",
                queryset=CampaignEvent.objects.filter(event_type=CampaignEvent.TYPE_FLOW, deleted_on=None),
                to_attr="flow_events",
            ),
            "flow_events__flow",
        )

        all_flows = self.flows.filter(deleted_on=None).exclude(is_system=True)

        if include_campaigns:
            all_campaigns = (
                self.campaigns.filter(deleted_on=None).select_related("group").prefetch_related(*campaign_prefetches)
            )
        else:
            all_campaigns = Campaign.objects.none()

        if not include_archived:
            all_flows = all_flows.filter(is_archived=False)
            all_campaigns = all_campaigns.filter(is_archived=False)

        # build dependency graph for all flows and campaigns
        dependencies = defaultdict(set)
        for flow in all_flows:
            dependencies[flow] = flow.get_export_dependencies()
        for campaign in all_campaigns:
            dependencies[campaign] = set([e.flow for e in campaign.flow_events])

        # replace any dependency on a group with that group's associated campaigns - we're not actually interested
        # in flow-group-flow relationships - only relationships that go through a campaign
        campaigns_by_group = defaultdict(list)
        if include_campaigns:
            for campaign in self.campaigns.filter(deleted_on=None).select_related("group"):
                campaigns_by_group[campaign.group].append(campaign)

        for c, deps in dependencies.items():
            if isinstance(c, Flow):
                for d in list(deps):
                    # not interested in groups or fields for now
                    if isinstance(d, ContactField):
                        deps.remove(d)
                    if isinstance(d, ContactGroup):
                        deps.remove(d)
                        deps.update(campaigns_by_group[d])

        if include_triggers:
            all_triggers = self.triggers.filter(is_archived=False, deleted_on=None).select_related("flow")
            for trigger in all_triggers:
                dependencies[trigger] = {trigger.flow}

        # make dependencies symmetric, i.e. if A depends on B, B depends on A
        for c, deps in dependencies.copy().items():
            for d in deps:
                dependencies[d].add(c)

        return dependencies

    def resolve_dependencies(
        self, flows, campaigns, include_campaigns=True, include_triggers=False, include_archived=False
    ):
        """
        Given a set of flows and and a set of campaigns, returns a new set including all dependencies
        """
        dependencies = self.generate_dependency_graph(
            include_campaigns=include_campaigns, include_triggers=include_triggers, include_archived=include_archived
        )

        primary_components = set(itertools.chain(flows, campaigns))
        all_components = set()

        def add_component(c):
            if c in all_components:
                return

            all_components.add(c)
            if c in primary_components:
                primary_components.remove(c)

            for d in dependencies[c]:
                add_component(d)

        while primary_components:
            component = next(iter(primary_components))
            add_component(component)

        return all_components

    def initialize(self, sample_flows=True):
        """
        Initializes an organization, creating all the dependent objects we need for it to work properly.
        """
        from temba.contacts.models import ContactField, ContactGroup
        from temba.knowledge.models import KnowledgeSource
        from temba.tickets.models import Team, Topic

        ContactGroup.create_system_groups(self)
        ContactField.create_system_fields(self)
        Team.create_system(self)
        Topic.create_system(self)
        KnowledgeSource.create_system(
            self
        )  # both system sources; MUST be last so seeded UUIDs stay stable in test dumps

        # we should be called within a transaction, create the sample flows when its committed
        if sample_flows:
            on_transaction_commit(lambda: self.create_sample_flows(f"https://{self.get_brand_domain()}"))

    def soft_delete(self, user, *, deactivate_users=True):
        """
        Soft deletes this org. Actual deletion of org data won't happen until after 7 days.
        """

        if self.deleted_on:  # already deleted, nothing to do here
            return

        # soft delete any child orgs, in a consistent order
        for child in self.children.order_by("id"):
            child.soft_delete(user, deactivate_users=deactivate_users)

        audit.record("workspace.deleted", org=self, actor=user)

        # deactivate ourselves
        self.modified_by = user
        self.deleted_on = timezone.now()
        self.save(update_fields=("deleted_on", "modified_by", "modified_on"))

        # logged once committed so that a deletion which is rolled back isn't
        name, org_id = self.name, self.id
        on_transaction_commit(lambda: logger.warning(f"soft deleted '{name}' (#{org_id})"))

        # and immediately delete our channels to halt messaging
        for channel in self.channels.filter(deleted_on=None):
            channel.soft_delete(user)

        # deactivate any user that belongs only to us
        if deactivate_users:
            for org_user in self.users.all():
                # check if this user has access to any other org
                other_orgs = org_user.get_orgs().exclude(id=self.id)
                if not other_orgs:
                    org_user.release(user)

        # remove all the org users
        for org_user in self.users.all():
            self.remove_user(org_user)

    def delete(self) -> dict:
        """
        Does an actual delete of this org, returning counts of what was deleted.
        """

        from temba.msgs.models import Msg

        assert self.deleted_on, "can't delete org which hasn't been soft deleted"
        assert self.deleted_on < timezone.now() - timedelta(days=7), "can't delete org which was soft deleted recently"
        assert not self.purged_on, "can't delete org twice"

        user = self.modified_by
        counts = defaultdict(int)

        delete_in_batches(self.notifications.all())
        delete_in_batches(self.incidents.all())
        delete_in_batches(self.invitations.all())
        delete_in_batches(self.flow_labels.all())

        for exp in self.exports.all():
            exp.delete()

        for imp in self.contact_imports.all():
            imp.delete()

        for label in self.msgs_labels.all():
            label.soft_delete(user)
            label.delete()

        while True:
            msg_batch = list(self.msgs.all()[:1000])
            if not msg_batch:
                break
            Msg.bulk_delete(msg_batch)
            counts["messages"] += len(msg_batch)

        # delete all our campaigns and associated events
        for c in self.campaigns.all():
            c.delete()

        # soft delete flows (actual deletion occurs later after contacts and tickets are gone)
        # we want to manually delete runs so we don't fire a mailroom task to do it
        for flow in self.flows.all():
            flow.soft_delete(user, interrupt_sessions=False)

        # delete runs and keep the count
        counts["runs"] = delete_in_batches(self.runs.all())

        # delete contact-related data
        for source in self.sources.all():
            source.delete()  # batched purge of chunks, items, articles, images + their storage objects
        delete_in_batches(self.shortcuts.all())
        delete_in_batches(self.tickets.all())
        delete_in_batches(self.topics.all())
        delete_in_batches(
            OrgMembership.objects.filter(org=self)
        )  # any added since soft deletion would block team deletion
        delete_in_batches(self.teams.all())
        delete_in_batches(self.airtime_transfers.all())

        # delete our contacts
        for contact in self.contacts.all():
            # soft delete synchronously and don't deindex as that will happen for the whole org, or interrupt as we
            # don't want to fire mailroom tasks for flows we've already deleted
            counts_for_contact = contact.soft_delete(user, immediately=True, deindex=False, interrupt=False)
            contact.delete()

            counts.update(counts_for_contact)
            counts["contacts"] += 1

        # delete any remaining orphaned URNs
        self.urns.all().delete()

        # delete our fields
        for field in self.fields.all():
            field.delete()

        # delete our groups
        for group in self.groups.all():
            group.soft_delete(user, immediate=True)
            group.delete()

        # delete our channels
        for channel in self.channels.all():
            channel.delete()

        for glob in self.globals.all():
            glob.delete()

        for agent in self.agents.all():
            agent.delete()

        for llm in self.llms.all():
            llm.delete()

        for flow in self.flows.all():
            flow.delete()

        delete_in_batches(self.webhookevent_set.all())

        for resthook in self.resthooks.all():
            resthook.soft_delete(user)
            resthook.delete()

        # delete our broadcasts
        for bcast in self.broadcasts.filter(parent=None):
            bcast.delete()

        Archive.delete_for_org(self)

        # delete other related objects
        delete_in_batches(self.api_tokens.all(), pk="key")
        delete_in_batches(self.schedules.all())
        delete_in_batches(self.boundaryalias_set.all())
        delete_in_batches(self.templates.all())

        # needs to come after deletion of other things as those insert new negative counts
        delete_in_batches(self.counts.all())

        delete_in_batches(self.org_tallies.all(), pk="pk")

        # now that contacts are no longer in the database, we can start de-indexing them from search
        mailroom.get_client().org_deindex(self)

        # save when we were actually purged
        self.modified_on = timezone.now()
        self.purged_on = timezone.now()
        self.config = {}
        self.save(update_fields=("modified_on", "purged_on", "config"))

        return counts

    def __repr__(self):
        return f'<Org: id={self.id} name="{self.name}">'

    def __str__(self):
        return self.name

    class Meta:
        constraints = [
            # a restricted org always has a reason, a suspended org keeps any reason, and only a suspended org can be
            # scheduled for deletion
            models.CheckConstraint(
                condition=Q(status="A", status_reason__isnull=True, suspends_on__isnull=True, deletes_on__isnull=True)
                | Q(status="R", status_reason__isnull=False, status_changed_on__isnull=False, deletes_on__isnull=True)
                | Q(status="S", suspends_on__isnull=True, status_changed_on__isnull=False),
                name="orgs_org_status_consistent",
            )
        ]


class OrgMembership(models.Model):
    org = models.ForeignKey(Org, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role_code = models.CharField(max_length=1)
    team = models.ForeignKey("tickets.Team", on_delete=models.PROTECT, null=True)
    can_assign = models.BooleanField(default=True)
    can_reply_non_own = models.BooleanField(default=True)
    email_notifications = models.BooleanField(default=True)  # whether notifications in this workspace are also emailed
    last_seen_on = models.DateTimeField(null=True)

    @property
    def role(self):
        return OrgRole.from_code(self.role_code)

    def record_seen(self):
        r = get_valkey_connection()
        r.sadd("org_members_seen", self.id)

    @classmethod
    def get_seen(self) -> list:
        r = get_valkey_connection()
        return [k.decode() for k in r.spop("org_members_seen", r.scard("org_members_seen"))]

    class Meta:
        unique_together = (("org", "user"),)


def get_import_upload_path(instance: Any, filename: str):
    assert instance.org_id and instance.uuid

    ext = Path(filename).suffix.lower()
    return f"orgs/{instance.org_id}/org_imports/{instance.uuid}{ext}"


class ImportContext:
    """
    What validating one part of an import needs to know about the rest of it, for the references between its parts
    """

    def __init__(self, org, import_def: dict, *, deep: bool):
        self.org = org
        self.import_def = import_def
        self.deep = deep  # whether to make checks which need mailroom

    @cached_property
    def flow_uuids(self) -> set:
        # read on first use, i.e. once flows have been validated and migrated
        from temba.flows.models import Flow

        return {Flow.get_import_def_attr(d, "uuid") for d in self.import_def.get("flows", [])}

    def has_flow(self, uuid) -> bool:
        """
        Whether a reference to a flow can be resolved, either to a flow in the file or in the workspace
        """
        if not isinstance(uuid, str) or not is_uuid(uuid):
            return False

        return uuid in self.flow_uuids or self.org.flows.filter(uuid=uuid, deleted_on=None).exists()

    @staticmethod
    def label(value) -> str:
        """
        Gets a value which identifies an item in error messages, which may itself be missing or invalid
        """
        return value if isinstance(value, str) else ""


class OrgImport(CreatedByMixin):
    STATUS_PENDING = "P"
    STATUS_PROCESSING = "O"
    STATUS_COMPLETE = "C"
    STATUS_FAILED = "F"
    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_COMPLETE, "Complete"),
        (STATUS_FAILED, "Failed"),
    )

    uuid = models.UUIDField(unique=True, default=uuid4)
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="imports")
    file = models.FileField(upload_to=get_import_upload_path)
    status = models.CharField(max_length=1, default=STATUS_PENDING, choices=STATUS_CHOICES)
    errors = ArrayField(models.TextField(), null=True)  # why the import failed, if the file was at fault
    modified_on = models.DateTimeField(default=timezone.now, editable=False)  # when the import finished

    def start(self):
        from .tasks import perform_import

        on_transaction_commit(lambda: perform_import.delay(self.id))

    def perform(self):
        assert self.status == self.STATUS_PENDING, "trying to start an already started import"

        # mark us as processing to prevent double starting
        self.status = self.STATUS_PROCESSING
        self.save(update_fields=("status",))
        try:
            org = self.org
            link = f"https://{org.get_brand_domain()}"
            try:
                data = json.loads(force_str(self.file.read()))
            except ValueError:
                raise ValidationError(_("This file is not a valid flow definition file."))

            org.import_app(data, self.created_by, link)
        except (ValidationError, mailroom.FlowValidationException) as e:
            with translation.override(self.created_by.language):
                if isinstance(e, ValidationError):
                    self.errors = [str(m) for m in e.messages]
                else:  # flows are validated up front, so this would be a part mailroom only rejects on import
                    self.errors = [str(_("This file contains an invalid flow: %(error)s") % {"error": str(e)})]

            self._fail()
        except Exception as e:
            self._fail()

            # this is an unexpected error, report it to sentry
            logger = logging.getLogger(__name__)
            logger.error("Exception on app import: %s" % str(e), exc_info=True)

        else:
            self.status = self.STATUS_COMPLETE
            self.modified_on = timezone.now()
            self.save(update_fields=("status", "modified_on"))

    def _fail(self):
        self.status = self.STATUS_FAILED
        self.modified_on = timezone.now()
        self.save(update_fields=("status", "errors", "modified_on"))


class Invitation(CreatedByMixin, ModifiedByMixin):
    """
    An invitation to an e-mail address to join an org as a specific role.
    """

    STATUS_PENDING = "P"
    STATUS_ACCEPTED = "A"
    STATUS_REVOKED = "R"
    STATUS_EXPIRED = "E"
    STATUS_CHOICES = (
        (STATUS_PENDING, _("Pending")),
        (STATUS_ACCEPTED, _("Accepted")),
        (STATUS_REVOKED, _("Revoked")),
        (STATUS_EXPIRED, _("Expired")),
    )

    # how long invitations are kept, and shown to admins, once they're no longer pending
    RETAIN_FOR = timedelta(days=30)

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="invitations")
    email = models.EmailField()
    secret = models.CharField(max_length=64, unique=True)
    role_code = models.CharField(max_length=1, choices=OrgRole.choices(), default=OrgRole.EDITOR.code)
    team = models.ForeignKey("tickets.Team", on_delete=models.PROTECT, null=True, related_name="invitations")
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default=STATUS_PENDING)

    @classmethod
    def create(cls, org, user, email: str, role: OrgRole, *, team=None):
        assert not team or org == team.org

        invitation = cls.objects.create(
            org=org,
            email=User.objects.normalize_email(email),
            role_code=role.code,
            team=team,
            created_by=user,
            modified_by=user,
        )

        audit.record("workspace.invitation_created", org=org, email=invitation.email, role=role.code)
        return invitation

    def save(self, *args, **kwargs):
        if not self.secret:
            self.secret = generate_secret(64)

        return super().save(*args, **kwargs)

    @property
    def role(self):
        return OrgRole.from_code(self.role_code)

    def send(self):
        sender = EmailSender.from_email_type(self.org.branding, "notifications")
        sender.send(
            [self.email],
            "orgs/email/invitation_email",
            {
                "org": self.org,
                "invitation": self,
            },
            _("[%(name)s] Invitation to join workspace") % {"name": self.org.name},
        )

    def accept(self, user):
        from temba.notifications.types.builtin import InvitationAcceptedNotificationType

        self.org.add_user(user, self.role, team=self.team)

        InvitationAcceptedNotificationType.create(self, user)

        self._finish(self.STATUS_ACCEPTED)

    def revoke(self, user):
        self._finish(self.STATUS_REVOKED, user)

    def expire(self):
        self._finish(self.STATUS_EXPIRED)

    def _finish(self, status: str, user=None):
        assert self.status == self.STATUS_PENDING

        self.status = status
        self.modified_on = timezone.now()
        self.modified_by = user or self.modified_by
        self.save(update_fields=("status", "modified_by", "modified_on"))


class ExportType:
    slug: str
    name: str
    download_prefix: str
    download_template = "orgs/export_download.html"

    @classmethod
    def has_recent_unfinished(cls, org) -> bool:
        """
        Checks for unfinished exports created in the last 4 hours for this org
        """

        day_ago = timezone.now() - timedelta(hours=4)

        return Export.get_unfinished(org, cls.slug).filter(created_on__gt=day_ago).order_by("created_on").exists()

    def write(self, export) -> tuple:  # pragma: no cover
        """
        Should return tuple of 1) temporary file handle, 2) file extension, 3) count of items exported
        """
        pass

    def get_download_context(self, export) -> dict:  # pragma: no cover
        return {}


class DefinitionExport(ExportType):
    """
    Export of definitions
    """

    slug = "definition"
    name = _("Definitions")
    download_prefix = "orgs_export"
    download_template = "orgs/definitions_download.html"

    @classmethod
    def create(cls, org, user, flows=[], campaigns=[]):
        export = Export.objects.create(
            org=org,
            export_type=cls.slug,
            config={
                "flow_ids": [f.id for f in flows],
                "campigns_ids": [c.id for c in campaigns],
            },
            created_by=user,
        )
        return export

    def get_flows(self, export):
        flow_ids = export.config.get("flow_ids")

        return export.org.flows.filter(id__in=flow_ids, deleted_on=None)

    def get_campaigns(self, export):
        campigns_ids = export.config.get("campigns_ids")

        return export.org.campaigns.filter(id__in=campigns_ids, deleted_on=None)

    def write(self, export) -> tuple:
        org = export.org
        flows = self.get_flows(export)
        campaigns = self.get_campaigns(export)

        components = set(itertools.chain(flows, campaigns))

        # add triggers for the selected flows
        for flow in flows:
            components.update(flow.triggers.filter(deleted_on=None, is_archived=False))

        export_defs = org.export_definitions(f"https://{org.get_brand_domain()}", components)

        temp_file = NamedTemporaryFile(delete=False, suffix=".json", mode="w+", encoding="utf8")
        json.json.dump(export_defs, temp_file)
        temp_file.flush()

        return temp_file, "json", len(components)

    def get_download_context(self, export) -> dict:
        flows = self.get_flows(export)
        campaigns = self.get_campaigns(export)
        return {
            "campaigns": [dict(uuid=c.uuid, name=c.name) for c in campaigns],
            "flows": [dict(uuid=f.uuid, name=f.name) for f in flows],
        }


class Export(UUIDMixin, CreatedByMixin):
    """
    An export of workspace data initiated by a user
    """

    STATUS_PENDING = "P"
    STATUS_PROCESSING = "O"
    STATUS_COMPLETE = "C"
    STATUS_FAILED = "F"
    STATUS_CHOICES = (
        (STATUS_PENDING, _("Pending")),
        (STATUS_PROCESSING, _("Processing")),
        (STATUS_COMPLETE, _("Complete")),
        (STATUS_FAILED, _("Failed")),
    )

    # log progress after this number of exported objects have been exported
    LOG_PROGRESS_PER_ROWS = 10000

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="exports")
    export_type = models.CharField(max_length=20)
    status = models.CharField(max_length=1, default=STATUS_PENDING, choices=STATUS_CHOICES)
    num_records = models.IntegerField(null=True)
    path = models.CharField(null=True, max_length=2048)

    # date range (optional depending on type)
    start_date = models.DateField(null=True)
    end_date = models.DateField(null=True)

    # additional type specific filtering and extra columns
    config = models.JSONField(default=dict)

    modified_on = models.DateTimeField(default=timezone.now)

    def start(self):
        from .tasks import perform_export

        audit.record("export.started", user=self.created_by, org=self.org, export=str(self.uuid), type=self.export_type)

        perform_export.delay(self.id)

    def perform(self):
        from temba.notifications.types.builtin import ExportFinishedNotificationType

        assert self.status != self.STATUS_PROCESSING, "can't start an export that's already processing"

        self.status = self.STATUS_PROCESSING
        self.save(update_fields=("status", "modified_on"))

        try:
            temp_file, extension, num_records = self.type.write(self)

            # save file to storage
            path = f"orgs/{self.org.id}/{self.type.slug}_exports/{self.uuid}.{extension}"
            default_storage.save(path, File(temp_file))

            # remove temporary file
            if hasattr(temp_file, "delete"):
                if temp_file.delete is False:  # pragma: no cover
                    os.unlink(temp_file.name)
            else:  # pragma: no cover
                os.unlink(temp_file.name)

        except Exception as e:  # pragma: no cover
            self.status = self.STATUS_FAILED
            self.save(update_fields=("status", "modified_on"))
            raise e
        else:
            self.status = self.STATUS_COMPLETE
            self.num_records = num_records
            self.path = path
            self.save(update_fields=("status", "num_records", "path", "modified_on"))

            ExportFinishedNotificationType.create(self)

    @classmethod
    def get_unfinished(cls, org, export_type: str):
        """
        Returns all unfinished exports
        """
        return cls.objects.filter(
            org=org, export_type=export_type, status__in=(cls.STATUS_PENDING, cls.STATUS_PROCESSING)
        )

    def get_date_range(self) -> tuple:
        """
        Gets the since > until datetimes of items to export.
        """
        tz = self.org.timezone
        start_date = max(datetime.combine(self.start_date, datetime.min.time()).replace(tzinfo=tz), self.org.created_on)
        end_date = datetime.combine(self.end_date, datetime.max.time()).replace(tzinfo=tz)
        return start_date, end_date

    def get_contact_fields(self):
        ids = self.config.get("with_fields", [])
        id_by_order = {id: i for i, id in enumerate(ids)}
        return sorted(self.org.fields.filter(id__in=ids), key=lambda o: id_by_order[o.id])

    def get_contact_groups(self):
        ids = self.config.get("with_groups", [])
        id_by_order = {id: i for i, id in enumerate(ids)}
        return sorted(self.org.groups.filter(id__in=ids), key=lambda o: id_by_order[o.id])

    def get_contact_headers(self) -> list:
        """
        Gets the header values common to exports with contacts.
        """
        cols = ["Contact UUID", "Contact Name", "URN Scheme"]
        if self.org.is_anon:
            cols.append("Anon Value")
        else:
            cols.append("URN Value")

        for cf in self.get_contact_fields():
            cols.append("Field:%s" % cf.name)

        for cg in self.get_contact_groups():
            cols.append("Group:%s" % cg.name)

        return cols

    def get_contact_columns(self, contact, urn: str = "") -> list:
        """
        Gets the column values for the given contact.
        """
        from temba.contacts.models import URN

        if urn == "":
            urn_obj = contact.get_urn()
            urn_scheme, urn_path = (urn_obj.scheme, urn_obj.path) if urn_obj else (None, None)
        elif urn is not None:  # pragma: no cover
            urn_scheme = URN.to_parts(urn)[0]
            urn_path = URN.format(urn, international=False, formatted=False)
        else:
            urn_scheme, urn_path = None, None  # pragma: no cover

        cols = [str(contact.uuid), contact.name, urn_scheme]
        if self.org.is_anon:
            cols.append(contact.ref)
        else:
            cols.append(urn_path)

        for cf in self.get_contact_fields():
            cols.append(contact.get_field_display(cf))

        memberships = set(contact.groups.all())

        for cg in self.get_contact_groups():
            cols.append(cg in memberships)

        return cols

    @classmethod
    def _get_types(cls) -> dict:
        return {t.slug: t() for t in ExportType.__subclasses__()}

    @property
    def type(self):
        return self._get_types()[self.export_type]

    def get_raw_url(self) -> tuple[str]:
        """
        Gets the raw storage URL
        """

        filename = self._get_download_filename()
        url = default_storage.url(
            self.path,
            parameters=dict(ResponseContentDisposition=f"attachment;filename={filename}"),
            http_method="GET",
        )

        return url

    def _get_download_filename(self):
        """
        Create a more user friendly filename for download
        """
        _, extension = self.path.rsplit(".", 1)
        date_str = datetime.today().strftime(r"%Y%m%d")
        return f"{self.type.download_prefix}_{date_str}.{extension}"

    @property
    def notification_export_type(self):
        return self.type.slug

    def get_notification_scope(self) -> str:
        return f"{self.notification_export_type}:{self.id}"

    def delete(self):
        self.notifications.all().delete()

        if self.path:
            default_storage.delete(self.path)

        super().delete()

    def __repr__(self):  # pragma: no cover
        return f'<Export: id={self.id} type="{self.export_type}">'


class ItemCount(BaseScopedCount):
    """
    Org-level counts of things.
    """

    squash_over = ("org_id", "scope")

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="counts", db_index=False)  # indexed below

    class Meta:
        indexes = [
            models.Index("org", OpClass("scope", name="varchar_pattern_ops"), name="orgcount_org_scope"),
            # for squashing task
            models.Index(name="orgcount_unsquashed", fields=("org", "scope"), condition=Q(is_squashed=False)),
        ]
        constraints = [
            models.UniqueConstraint(name="orgcount_squashed", fields=("org", "scope"), condition=Q(is_squashed=True))
        ]


class BaseTally(models.Model):
    """
    Base for totals keyed by an owner and a scope. Writers increment a global hash in Valkey which mailroom flushes into
    these rows in batches, so a total is the sum of both. Key layout, and how to read both consistently, must match
    gocommon's tallies package. Mailroom drops rows whose total reaches zero, so a missing row means zero.

    Daily totals end their scope with @ and the date, e.g. "emails/shared@2026-11-02", and may be given an expiry by
    mailroom when first flushed. Rows without one are kept forever.

    Scopes use the C collation so that the primary key can serve exact, prefix and range lookups with plain operators.
    """

    KEY_BASE = "tallies"
    LIVE_KEY = "{tallies}:live"
    FLUSHING_KEY = "{tallies}:flushing"
    BATCH_KEY = "{tallies}:batch"
    BATCH_ID_KEY = "{tallies}:batch_id"

    READ_ATTEMPTS = 3

    owner_field: str  # the foreign key leading the primary key
    field_prefixes: tuple[str, ...]  # prefixes of the owner id in Valkey hash fields, all of which are read

    scope = models.CharField(max_length=255, db_collation="C")
    count = models.BigIntegerField()
    expires_on = models.DateField(null=True)

    @classmethod
    def _get_totals(cls, owner_ids: list[int], scopes: list[str]) -> dict[tuple[int, str], int]:
        owner_ids = list(dict.fromkeys(owner_ids))
        scopes = list(dict.fromkeys(scopes))
        if not owner_ids or not scopes:
            return {}

        for _attempt in range(cls.READ_ATTEMPTS):
            totals, consistent = cls._read_totals(owner_ids, scopes)
            if consistent:
                return totals

        logger.warning(
            "tally totals may be overcounted after retries",
            extra={"table": cls._meta.db_table, "owner_ids": owner_ids, "scopes": scopes},
        )
        return totals

    @classmethod
    def _read_totals(cls, owner_ids: list[int], scopes: list[str]) -> tuple[dict[tuple[int, str], int], bool]:
        """
        Reads totals from Valkey and then the database, returning them and whether they're consistent, which they aren't
        if a batch was flushed in between, as it may have moved counts we read from Valkey into the rows we read.
        """
        # one loop so that each field stays aligned with the key it counts towards
        pairs = [((o, s), f"{p}{o}|{s}") for o in owner_ids for s in scopes for p in cls.field_prefixes]
        keys, fields = [k for k, _ in pairs], [f for _, f in pairs]

        r = get_valkey_connection()
        with r.pipeline(transaction=True) as pipe:
            for key in (cls.LIVE_KEY, cls.FLUSHING_KEY, cls.BATCH_KEY):
                pipe.hmget(key, fields)
            pipe.exists(cls.BATCH_KEY)
            pipe.get(cls.BATCH_ID_KEY)
            live, flushing, batch, batch_exists, batch_id = pipe.execute()

        # one statement so that the counts and the last batch come from the same snapshot
        owner_col = f"{cls.owner_field}_id"
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT f.last_batch, t.{owner_col}, t.scope, t.count
                  FROM (SELECT (SELECT last_batch FROM orgs_tallyflush WHERE name = %s) AS last_batch) f
             LEFT JOIN {cls._meta.db_table} t ON t.{owner_col} = ANY(%s) AND t.scope = ANY(%s)
                """,
                (cls.KEY_BASE, owner_ids, scopes),
            )
            rows = cursor.fetchall()

        last_batch = rows[0][0] or 0
        batch_id = int(batch_id or 0)
        include_batch = bool(batch_exists) and last_batch < batch_id
        consistent = last_batch <= batch_id

        totals = defaultdict(int)
        for _last_batch, owner_id, scope, count in rows:
            if scope is not None:
                totals[(owner_id, scope)] += count

        for values in (live, flushing, batch if include_batch else []):
            for key, count in zip(keys, values):
                if count is not None:
                    totals[key] += int(count)

        # totals which can go down may be buffered back to zero
        return {k: v for k, v in totals.items() if v != 0}, consistent

    @classmethod
    def _get_daily_totals(
        cls, owner_ids: list[int], scopes: list[str], since: date, until: date, using: str = DEFAULT_DB_ALIAS
    ) -> dict[tuple[int, date, str], int]:
        """
        Gets totals by owner id, day and scope for the given undated scopes of each of the given owners over days from
        since up to until, omitting those with no total. Only today's are read from Valkey too, as earlier days have
        been flushed.

        Earlier days are read from the database named by using, e.g. a read replica. Today's always come from the
        default database, as they must be read at the same moment as Valkey, which a lagging replica isn't, so it could
        be missing a batch which has just been flushed out of Valkey.
        """
        owner_ids = list(dict.fromkeys(owner_ids))
        scopes = list(dict.fromkeys(scopes))
        if not owner_ids or not scopes:
            return {}

        today = timezone.now().date()
        totals = {}

        # each scope's dated rows are a range of the primary key, as dates are fixed width
        if since < (before := min(until, today)):
            conds = " OR ".join(["(scope >= %s AND scope < %s)"] * len(scopes))
            bounds = [f"{s}@{d.isoformat()}" for s in scopes for d in (since, before)]

            with connections[using].cursor() as cursor:
                cursor.execute(
                    f"SELECT {cls.owner_field}_id, scope, count FROM {cls._meta.db_table} "
                    f"WHERE {cls.owner_field}_id = ANY(%s) AND ({conds})",
                    [owner_ids, *bounds],
                )

                for owner_id, scope, count in cursor.fetchall():
                    undated, day = scope.rsplit("@", 1)
                    totals[(owner_id, date.fromisoformat(day), undated)] = count

        if since <= today < until:
            suffix = f"@{today.isoformat()}"
            for (owner_id, scope), count in cls._get_totals(owner_ids, [s + suffix for s in scopes]).items():
                totals[(owner_id, today, scope.removesuffix(suffix))] = count

        return totals

    class Meta:
        abstract = True


class OrgTally(BaseTally):
    """
    Org-level totals of things which only go up.
    """

    owner_field = "org"
    field_prefixes = ("O", "")  # older writers may still be writing the org unprefixed

    pk = models.CompositePrimaryKey("org", "scope")
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="org_tallies", db_index=False)  # leads the key

    @classmethod
    def get_totals(cls, org, scopes: list[str]) -> dict[str, int]:
        """
        Gets totals by scope for the given scopes, omitting those with no total.
        """
        return {scope: count for (_, scope), count in cls.get_totals_by_org([org], scopes).items()}

    @classmethod
    def get_totals_by_org(cls, orgs, scopes: list[str]) -> dict[tuple[int, str], int]:
        """
        Gets totals by org id and scope for the given scopes in each of the given orgs, omitting those with no total.
        """
        return cls._get_totals([o.id for o in orgs], scopes)

    @classmethod
    def get_daily_totals(
        cls, org, scopes: list[str], since: date, until: date, using: str = DEFAULT_DB_ALIAS
    ) -> dict[tuple[date, str], int]:
        """
        Gets totals by day and scope for the given undated scopes over days from since up to until, omitting those with
        no total. See BaseTally._get_daily_totals for using.
        """
        totals = cls.get_daily_totals_by_org([org], scopes, since, until, using=using)
        return {(day, scope): count for (_, day, scope), count in totals.items()}

    @classmethod
    def get_daily_totals_by_org(
        cls, orgs, scopes: list[str], since: date, until: date, using: str = DEFAULT_DB_ALIAS
    ) -> dict[tuple[int, date, str], int]:
        """
        Gets totals by org id, day and scope for the given undated scopes in each of the given orgs over days from since
        up to until, omitting those with no total.
        """
        return cls._get_daily_totals([o.id for o in orgs], scopes, since, until, using=using)

    class Meta:
        indexes = [
            # for trimming
            models.Index(name="orgorgtally_expires_on", fields=("expires_on",), condition=Q(expires_on__isnull=False))
        ]


class TallyFlush(models.Model):
    """
    The last batch of tallies committed by mailroom's flush, by key base. Mailroom updates it in the same transaction as
    the counts so that flushes are exactly-once, and readers use it to tell whether a batch in Valkey is already here.
    """

    name = models.CharField(max_length=64, primary_key=True)
    last_batch = models.BigIntegerField()
