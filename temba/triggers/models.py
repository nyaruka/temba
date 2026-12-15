from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Case, Q, When
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.channels.models import Channel
from temba.contacts.models import Contact, ContactGroup
from temba.flows.models import Flow
from temba.orgs.models import Org
from temba.utils.models import CreatedByMixin, DeletedOnMixin, ModifiedByMixin, OrgLimitMixin, UUIDMixin
from temba.utils.uuid import is_uuid


class TriggerType:
    """
    Base class for trigger types.
    """

    code = None  # single char code used for database model
    slug = None  # used for URLs
    name = None

    # flow types allowed for this type
    allowed_flow_types = ()

    # whether the type should be included in exports
    exportable = True

    # which fields to include in exports
    export_fields = ("trigger_type", "flow", "groups", "exclude_groups")

    # which field must be non-empty when importing
    required_fields = ("trigger_type", "flow")

    # form class used for creation and updating
    form = None

    def get_instance_name(self, trigger):
        return f"{self.name} → {trigger.flow.name}"

    def export_def(self, trigger) -> dict:
        all_fields = {
            "trigger_type": trigger.trigger_type,
            "flow": trigger.flow.as_export_ref(),
            "channel": trigger.channel.as_export_ref() if trigger.channel else None,
            "groups": [group.as_export_ref() for group in trigger.groups.order_by("name")],
            "exclude_groups": [group.as_export_ref() for group in trigger.exclude_groups.order_by("name")],
            "keywords": trigger.keywords,
            "match_type": trigger.match_type,
        }
        return {f: all_fields[f] for f in self.export_fields}


class ChannelTriggerType(TriggerType):
    """
    Base class for trigger types based on channel activity.
    """

    # channels with these schemes or role allowed for this type
    allowed_channel_schemes = ()
    allowed_channel_role = None

    export_fields = TriggerType.export_fields + ("channel",)


class Trigger(UUIDMixin, OrgLimitMixin, CreatedByMixin, ModifiedByMixin, DeletedOnMixin):
    """
    A Trigger is used to start a user in a flow based on an event. For example, triggers might fire for missed calls,
    inbound messages starting with a keyword, or on a repeating schedule.
    """

    org_limit_key = Org.LIMIT_TRIGGERS

    TYPE_KEYWORD = "K"
    TYPE_SCHEDULE = "S"
    TYPE_INBOUND_CALL = "V"
    TYPE_MISSED_CALL = "M"
    TYPE_NEW_CONVERSATION = "N"
    TYPE_REFERRAL = "R"
    TYPE_CLOSED_TICKET = "T"
    TYPE_CATCH_ALL = "C"

    KEYWORD_MAX_LEN = 16

    MATCH_FIRST_WORD = "F"
    MATCH_ONLY_WORD = "O"
    MATCH_TYPES = (
        (MATCH_ONLY_WORD, _("Message contains only the keyword")),
        (MATCH_FIRST_WORD, _("Message starts with the keyword")),
    )

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="triggers")
    trigger_type = models.CharField(max_length=1, default=TYPE_KEYWORD)
    is_archived = models.BooleanField(default=False)
    flow = models.ForeignKey(Flow, on_delete=models.PROTECT, related_name="triggers")
    priority = models.IntegerField()

    # who trigger applies to
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, null=True, related_name="triggers")
    groups = models.ManyToManyField(ContactGroup, related_name="triggers_included")
    exclude_groups = models.ManyToManyField(ContactGroup, related_name="triggers_excluded")
    contacts = models.ManyToManyField(Contact, related_name="triggers")  # scheduled triggers only

    keywords = ArrayField(models.CharField(max_length=KEYWORD_MAX_LEN), null=True)
    match_type = models.CharField(max_length=1, choices=MATCH_TYPES, null=True)
    referrer_id = models.CharField(max_length=255, null=True)
    schedule = models.OneToOneField("schedules.Schedule", on_delete=models.PROTECT, null=True, related_name="trigger")

    @classmethod
    def get_countable_for_org(cls, org):
        # archived triggers don't fire, so they don't count against the org limit
        return super().get_countable_for_org(org).filter(is_archived=False)

    @classmethod
    def create(
        cls,
        org,
        user,
        trigger_type,
        flow,
        *,
        channel=None,
        groups=(),
        exclude_groups=(),
        contacts=(),
        keywords=None,
        schedule=None,
        match_type=None,
        **kwargs,
    ):
        assert flow.flow_type != Flow.TYPE_SURVEY, "can't create triggers for surveyor flows"
        assert trigger_type != cls.TYPE_KEYWORD or (keywords and match_type), "keywords required for keyword triggers"
        assert trigger_type != cls.TYPE_SCHEDULE or schedule, "schedule must be provided for scheduled triggers"
        assert trigger_type == cls.TYPE_SCHEDULE or not contacts, "contacts can only be provided for scheduled triggers"

        trigger = cls.objects.create(
            org=org,
            trigger_type=trigger_type,
            flow=flow,
            channel=channel,
            keywords=keywords,
            schedule=schedule,
            match_type=match_type,
            priority=cls._priority(channel, groups, exclude_groups),
            created_by=user,
            modified_by=user,
            **kwargs,
        )

        for group in groups:
            trigger.groups.add(group)
        for group in exclude_groups:
            trigger.exclude_groups.add(group)
        for contact in contacts:
            trigger.contacts.add(contact)

        # archive any conflicts
        for conflict in trigger._get_conflicts():
            conflict.archive(user)

        if trigger.channel:
            trigger.channel.type.activate_trigger(trigger)

        return trigger

    @classmethod
    def _priority(cls, channel, groups, exclude_groups) -> int:
        """
        Calculate priority based on specificity
        """
        priority = 0
        if channel:
            priority += 4
        if groups:
            priority += 2
        if exclude_groups:
            priority += 1
        return priority

    def archive(self, user):
        self.modified_by = user
        self.is_archived = True
        self.save(update_fields=("modified_by", "modified_on", "is_archived"))

        if self.schedule:
            self.schedule.pause()

        if self.channel:
            self.channel.type.deactivate_trigger(self)

    def restore(self, user):
        self.modified_by = user
        self.is_archived = False
        self.save(update_fields=("modified_by", "modified_on", "is_archived"))

        # a suspended org's schedules stay paused until it's reactivated
        if self.schedule and self.org.status != self.org.STATUS_SUSPENDED:
            self.schedule.resume()

        # archive any conflicts
        for conflict in self._get_conflicts():
            conflict.archive(user)

        if self.channel:
            self.channel.type.activate_trigger(self)

    def _get_conflicts(self):
        return Trigger.get_conflicts(
            self.org, self.trigger_type, self.channel, self.groups.all(), self.keywords, self.referrer_id
        ).exclude(id=self.id)

    @classmethod
    def get_conflicts(
        cls,
        org,
        trigger_type: str,
        channel=None,
        groups=None,
        keywords: list[str] = None,
        referrer_id: str = None,
        include_archived=False,
    ):
        """
        Gets the triggers that would conflict with the given trigger field values
        """

        if trigger_type == Trigger.TYPE_SCHEDULE:  # schedule triggers never conflict
            return cls.objects.none()

        conflicts = org.triggers.filter(deleted_on=None, trigger_type=trigger_type)

        if not include_archived:
            conflicts = conflicts.filter(is_archived=False)

        if channel:
            conflicts = conflicts.filter(channel=channel)
        else:
            conflicts = conflicts.filter(channel=None)

        if groups:
            conflicts = conflicts.filter(groups__in=groups)  # any overlap in groups is a conflict
        else:
            conflicts = conflicts.filter(groups=None)

        if keywords:
            conflicts = conflicts.filter(keywords__overlap=keywords)

        if referrer_id:
            conflicts = conflicts.filter(referrer_id__iexact=referrer_id)
        else:
            conflicts = conflicts.filter(Q(referrer_id=None) | Q(referrer_id=""))

        return conflicts

    @classmethod
    def validate_import_def(cls, definition: dict, context) -> list:
        """
        Validates a trigger definition being imported, normalizing legacy forms of it in place
        """
        from .types import TYPES_BY_CODE, KeywordTriggerType

        # older exports have a single keyword
        if "keyword" in definition:
            definition["keywords"] = [definition.pop("keyword")]

        # if channel is just a UUID, convert to reference object
        if isinstance(definition.get("channel"), str):
            definition["channel"] = {"uuid": definition["channel"], "name": ""}

        flow_ref = definition.get("flow")
        flow_name = context.label(flow_ref.get("name")) if isinstance(flow_ref, dict) else ""

        type_code = definition.get("trigger_type")
        trigger_type = TYPES_BY_CODE.get(type_code) if isinstance(type_code, str) else None

        # fields which don't apply to the trigger's type are ignored on import, so aren't checked
        applies = set(trigger_type.export_fields) if trigger_type else {"flow"}
        required = set(trigger_type.required_fields) if trigger_type else {"flow"}

        def is_valid(attr: str) -> bool:
            value = definition.get(attr)
            if not value:
                return attr not in required
            if attr == "flow":
                return isinstance(value, dict) and isinstance(value.get("uuid"), str)
            if attr in ("groups", "exclude_groups"):
                return isinstance(value, list) and all(ContactGroup.is_valid_import_ref(r) for r in value)
            if attr == "channel":
                uuid = value.get("uuid") if isinstance(value, dict) else None
                return isinstance(value, dict) and (not uuid or (isinstance(uuid, str) and is_uuid(uuid)))
            if attr == "match_type":
                return value in {m[0] for m in cls.MATCH_TYPES}

            # keywords
            return isinstance(value, list) and all(
                isinstance(k, str) and KeywordTriggerType.is_valid_keyword(k) for k in value
            )

        invalid = [] if trigger_type else ["trigger_type"]
        invalid += [
            a
            for a in ("flow", "groups", "exclude_groups", "channel", "keywords", "match_type")
            if a in applies and not is_valid(a)
        ]

        errors = [
            ValidationError(
                _('Trigger for flow "%(flow)s" has an invalid %(attr)s.'), params={"flow": flow_name, "attr": attr}
            )
            for attr in invalid
        ]

        if "flow" not in invalid and not context.has_flow(flow_ref["uuid"]):
            errors.append(
                ValidationError(
                    _(
                        "Trigger for flow \"%(flow)s\" can't be imported because the flow isn't in this file or workspace."
                    ),
                    params={"flow": flow_name},
                )
            )

        return errors

    @classmethod
    def import_triggers(cls, org, user, trigger_defs, same_site=False):
        """
        Import triggers from a list of exported triggers
        """

        for trigger_def in trigger_defs:
            cls.import_def(org, user, trigger_def, same_site=same_site)

    @classmethod
    def import_def(cls, org, user, definition: dict, same_site: bool = False):
        trigger_type = cls.get_type(code=definition["trigger_type"])

        # only consider fields which are valid for this type of trigger
        trigger_def = {k: v for k, v in definition.items() if k in trigger_type.export_fields}

        flow_uuid = trigger_def["flow"]["uuid"]
        flow = org.flows.get(uuid=flow_uuid, deleted_on=None)

        # flow types can't be checked before the flows in the same export are imported, and are checked before
        # resolving groups so that a skipped trigger doesn't leave behind groups that nothing uses
        if flow.flow_type not in trigger_type.allowed_flow_types:
            return None

        # resolve groups and channel
        groups = cls._resolve_import_groups(org, user, same_site, trigger_def.get("groups", []))
        exclude_groups = cls._resolve_import_groups(org, user, same_site, trigger_def.get("exclude_groups", []))

        channel = None
        if "channel" in trigger_def and isinstance(trigger_def["channel"], dict):
            channel = org.channels.filter(uuid=trigger_def["channel"].get("uuid") or None, deleted_on=None).first()

        keywords = trigger_def.get("keywords")
        match_type = None
        if trigger_type.code == Trigger.TYPE_KEYWORD:
            match_type = trigger_def.get("match_type", Trigger.MATCH_FIRST_WORD)

        # see if that trigger already exists
        conflicts = cls.get_conflicts(
            org,
            trigger_def["trigger_type"],
            groups=groups,
            keywords=keywords,
            channel=channel,
            include_archived=True,
        )

        # if one of our conflicts is an exact match, we can keep it
        exact_match = conflicts.filter(flow=flow).order_by("-created_on").first()
        if exact_match and set(exact_match.exclude_groups.all()) != set(exclude_groups):
            exact_match = None

        if exact_match:
            # tho maybe it needs restored...
            if exact_match.is_archived:
                exact_match.restore(user)

            return exact_match
        elif cls.is_limit_reached(org):
            # matching an existing trigger is always allowed, but we can't create new ones over the limit
            return None
        else:
            return cls.create(
                org,
                user,
                trigger_def["trigger_type"],
                flow,
                channel=channel,
                groups=groups,
                exclude_groups=exclude_groups,
                keywords=keywords,
                match_type=match_type,
            )

    @classmethod
    def _resolve_import_groups(cls, org, user, same_site: bool, specs):
        groups = []
        for spec in specs:
            group = None

            if same_site:  # pragma: needs cover
                group = ContactGroup.get_groups(org).filter(uuid=spec.get("uuid") or None).first()

            if not group:
                group = ContactGroup.get_group_by_name(org, spec["name"])

            if not group:
                group = ContactGroup.create_manual(org, user, spec["name"])  # pragma: needs cover

            if group.deleted_on:  # pragma: needs cover
                group.deleted_on = None
                group.save(update_fields=("deleted_on", "modified_on"))

            groups.append(group)

        return groups

    @classmethod
    def apply_action_archive(cls, user, triggers):
        for trigger in triggers:
            trigger.archive(user)

    @classmethod
    def apply_action_restore(cls, user, triggers):
        # work through all the restored triggers in order of most recent used
        for trigger in triggers.order_by("-modified_on"):
            if cls.is_limit_reached(trigger.org):
                raise ValidationError(_("This workspace has reached its limit of triggers."))

            trigger.restore(user)

    @classmethod
    def apply_action_delete(cls, user, triggers):
        for trigger in triggers:
            trigger.delete()

    def as_export_def(self) -> dict:
        """
        The definition of this trigger for export.
        """

        return self.type.export_def(self)

    def as_json(self, context=None) -> dict:
        """
        Internal API shape, consumed by the temba-trigger-list component. The type slug drives the row icon and
        which of the per-type fields (keywords, schedule, referrer) the details cell renders; channel/groups/contacts
        render as filter pills.
        """

        return {
            "uuid": str(self.uuid),
            "type": self.type.slug,
            "flow": {"uuid": str(self.flow.uuid), "name": self.flow.name},
            "channel": (
                {"uuid": str(self.channel.uuid), "name": self.channel.name, "icon": self.channel.type.icon}
                if self.channel
                else None
            ),
            "groups": [{"uuid": str(g.uuid), "name": g.name} for g in self.groups.all()],
            "exclude_groups": [{"uuid": str(g.uuid), "name": g.name} for g in self.exclude_groups.all()],
            "contacts": [{"uuid": str(c.uuid), "name": c.name} for c in self.contacts.all()],
            "keywords": self.keywords or [],
            "match_type": self.match_type,
            "referrer_id": self.referrer_id,
            "schedule": (
                {
                    "repeat_period": self.schedule.repeat_period,
                    "display": self.schedule.get_display(),
                    # a paused schedule (archiving pauses it, and it can be paused independently) can carry a
                    # stale next_fire — null it so the trigger reads as not scheduled
                    "next_fire": (
                        self.schedule.next_fire.isoformat()
                        if self.schedule.next_fire and not self.schedule.is_paused and not self.is_archived
                        else None
                    ),
                }
                if self.schedule
                else None
            ),
            "priority": self.priority,
            "created_on": self.created_on.isoformat(),
        }

    @classmethod
    def get_type(cls, *, code: str = None, slug: str = None):
        from .types import TYPES_BY_CODE, TYPES_BY_SLUG

        return TYPES_BY_CODE[code] if code else TYPES_BY_SLUG[slug]

    @property
    def type(self):
        return self.get_type(code=self.trigger_type)

    @property
    def name(self):
        return self.type.get_instance_name(self)

    @classmethod
    def type_order(cls):
        """
        Creates an order by expression based on order of type declarations.
        """

        from .types import TYPES_BY_CODE

        whens = [When(trigger_type=t.code, then=i) for i, t in enumerate(TYPES_BY_CODE.values())]
        return Case(*whens, default=100).asc()

    def soft_delete(self, user):
        """
        Soft deletes this trigger
        """

        schedule = self.schedule

        self.schedule = None
        self.deleted_on = timezone.now()
        self.modified_by = user
        self.save(update_fields=("schedule", "deleted_on", "modified_by", "modified_on"))

        if schedule:
            schedule.delete()

    def __repr__(self):
        return f'<Trigger: id={self.id} type={self.trigger_type} flow="{self.flow.name}">'

    class Meta:
        verbose_name = _("Trigger")
        verbose_name_plural = _("Triggers")
        constraints = [
            # ensure that scheduled triggers have a schedule
            models.CheckConstraint(
                condition=~Q(trigger_type="S") | Q(schedule__isnull=False) | Q(deleted_on__isnull=False),
                name="triggers_scheduled_trigger_has_schedule",
            ),
        ]
