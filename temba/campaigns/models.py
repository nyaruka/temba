from collections import defaultdict
from datetime import datetime, timedelta, timezone as tzone

from django_valkey import get_valkey_connection

from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Count, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _, ngettext

from temba import mailroom
from temba.contacts.models import ContactField, ContactGroup, ContactGroupCount
from temba.flows.models import Flow
from temba.orgs.models import Org
from temba.utils import json, languages, on_transaction_commit
from temba.utils.models import (
    CreatedByMixin,
    DeletedOnMixin,
    ModifiedByMixin,
    OrgAsset,
    UUIDMixin,
    delete_in_batches,
)
from temba.utils.uuid import is_uuid


class Campaign(DeletedOnMixin, OrgAsset):
    org = models.ForeignKey(Org, related_name="campaigns", on_delete=models.PROTECT)
    group = models.ForeignKey(ContactGroup, on_delete=models.PROTECT, related_name="campaigns")
    is_archived = models.BooleanField(default=False)

    @classmethod
    def create(cls, org, user, name, group):
        assert cls.is_valid_name(name), f"'{name}' is not a valid campaign name"

        return cls.objects.create(org=org, name=name, group=group, created_by=user, modified_by=user)

    def schedule_async(self):
        """
        Schedules or reschedules all the events in this campaign. Required on creation or when group changes.
        """

        for event in self.get_events().order_by("id"):
            event.schedule_async()

    def archive(self, user):
        self.is_archived = True
        self.modified_by = user
        self.modified_on = timezone.now()
        self.save(update_fields=("is_archived", "modified_by", "modified_on"))

    @classmethod
    def validate_import_def(cls, definition: dict, context) -> list:
        name, uuid, group, events = (definition.get(k) for k in ("name", "uuid", "group", "events"))
        invalid = []  # attributes which are invalid
        missing_flows = []  # names of flows referenced by events which can't be found

        if not isinstance(name, str) or not cls.clean_name(name):
            invalid.append("name")
        if uuid and not (isinstance(uuid, str) and is_uuid(uuid)):
            invalid.append("uuid")
        if not ContactGroup.is_valid_import_ref(group):
            invalid.append("group")
        if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
            invalid.append("events")
            events = []

        for event_def in events:
            for attr in CampaignEvent.get_invalid_import_attrs(event_def):
                if f"events.{attr}" not in invalid:
                    invalid.append(f"events.{attr}")

            flow_ref = event_def.get("flow")
            if event_def.get("event_type") == CampaignEvent.TYPE_FLOW and isinstance(flow_ref, dict):
                if not context.has_flow(flow_ref.get("uuid")):
                    missing_flows.append(context.label(flow_ref.get("name")))

        errors = [
            ValidationError(
                _('Campaign "%(name)s" has an invalid %(attr)s.'), params={"name": context.label(name), "attr": attr}
            )
            for attr in invalid
        ]
        errors += [
            ValidationError(
                _('Campaign "%(name)s" has an event for flow "%(flow)s" which isn\'t in this file or workspace.'),
                params={"name": context.label(name), "flow": flow},
            )
            for flow in dict.fromkeys(missing_flows)
        ]
        return errors

    @classmethod
    def import_campaigns(cls, org, user, campaign_defs, same_site=False) -> list:
        """
        Import campaigns from a list of exported campaigns
        """

        imported = []

        for campaign_def in campaign_defs:
            name = cls.clean_name(campaign_def["name"])
            group_ref = campaign_def["group"]
            campaign = None
            group = None

            # if export is from this site, lookup objects by UUID
            if same_site:
                group = ContactGroup.get_or_create(org, user, group_ref["name"], uuid=group_ref.get("uuid") or None)

                campaign = Campaign.objects.filter(org=org, uuid=campaign_def.get("uuid") or None).first()
                if campaign:  # pragma: needs cover
                    campaign.name = Campaign.get_unique_name(org, name, ignore=campaign)
                    campaign.save(update_fields=("name", "modified_on"))

            # fall back to lookups by name
            if not group:
                group = ContactGroup.get_or_create(org, user, group_ref["name"])

            if not campaign:
                campaign = Campaign.objects.filter(org=org, name=name).first()

            if not campaign:
                campaign_name = Campaign.get_unique_name(org, name)
                campaign = Campaign.create(org, user, campaign_name, group)
            else:
                campaign.group = group
                campaign.save(update_fields=("group", "modified_on"))

            # deactivate all of our events, we'll recreate these
            for event in campaign.events.all():
                event.soft_delete(user)

            # fill our campaign with events
            for event_spec in campaign_def["events"]:
                field_key = event_spec["relative_to"]["key"]

                if field_key in ("created_on", "last_seen_on"):
                    relative_to = org.fields.filter(key=field_key, is_system=True).first()
                else:
                    relative_to = ContactField.get_or_create(
                        org,
                        user,
                        key=field_key,
                        name=event_spec["relative_to"].get("label"),
                        value_type=ContactField.TYPE_DATETIME,
                    )

                start_mode = event_spec.get("start_mode", CampaignEvent.MODE_INTERRUPT)

                # create our message flow for message events
                if event_spec["event_type"] == CampaignEvent.TYPE_MESSAGE:
                    message = event_spec["message"]
                    base_language = event_spec.get("base_language")

                    # force the message value into a dict
                    if not isinstance(message, dict):
                        try:
                            decoded = json.loads(message)
                        except ValueError:
                            decoded = None

                        if isinstance(decoded, dict):
                            message = decoded
                        else:
                            # if it's not a language dict, turn it into one
                            message = dict(base=message)
                            base_language = "base"

                    # change base to und
                    if "base" in message:
                        message["und"] = message["base"]
                        del message["base"]
                        base_language = "und"

                    # ensure base language is valid
                    if base_language not in message:  # pragma: needs cover
                        base_language = next(iter(message))

                    CampaignEvent.create_message_event(
                        org,
                        user,
                        campaign,
                        relative_to,
                        event_spec["offset"],
                        event_spec["unit"],
                        {lang: {"text": val} for lang, val in message.items()},
                        base_language=base_language,
                        delivery_hour=event_spec["delivery_hour"],
                        start_mode=start_mode,
                    )
                else:
                    flow = Flow.objects.filter(
                        org=org, deleted_on=None, is_system=False, uuid=event_spec["flow"]["uuid"]
                    ).first()
                    if flow:
                        CampaignEvent.create_flow_event(
                            org,
                            user,
                            campaign,
                            relative_to,
                            event_spec["offset"],
                            event_spec["unit"],
                            flow,
                            event_spec["delivery_hour"],
                            start_mode=start_mode,
                        )

            imported.append(campaign)

        return imported

    @classmethod
    def apply_action_archive(cls, user, campaigns):
        for campaign in campaigns:
            campaign.archive(user)

    @classmethod
    def apply_action_restore(cls, user, campaigns):
        campaigns.update(is_archived=False, modified_by=user, modified_on=timezone.now())

        for campaign in campaigns:
            # for any flow events, ensure flows are restored as well
            events = (
                campaign.events.filter(deleted_on=None, event_type=CampaignEvent.TYPE_FLOW)
                .exclude(flow=None)
                .select_related("flow")
            )
            for event in events:
                event.flow.restore(user)

            campaign.schedule_async()

    def get_events(self):
        return self.events.filter(deleted_on=None).select_related("flow", "relative_to")

    def get_sorted_events(self):
        """
        Gets events sorted by relative_to+offset and with fire counts prefetched.
        """

        events = sorted(self.get_events(), key=lambda e: (e.relative_to.name, e.get_offset()))
        self.prefetch_fire_counts(events)
        return events

    def prefetch_fire_counts(self, events):
        """
        Prefetches contact fire counts for all events
        """

        scopes = [f"campfires:{e.id}:{e.fire_version}" for e in events]
        counts = self.org.counts.filter(scope__in=scopes).values_list("scope").annotate(total=Sum("count"))
        by_event = defaultdict(int)
        for count in counts:
            event_id = int(count[0].split(":")[1])
            by_event[event_id] = count[1]

        for event in events:
            setattr(event, "_fire_count", by_event[event.id])

    @classmethod
    def prefetch_list_counts(cls, campaigns, *, using="default"):
        """
        Prefetches the event and group-member counts required by as_json
        """

        event_counts = (
            CampaignEvent.objects.using(using)
            .filter(campaign__in=campaigns, deleted_on=None)
            .values("campaign_id")
            .annotate(total=Count("id"))
        )
        by_campaign = {c["campaign_id"]: c["total"] for c in event_counts}

        group_counts = (
            ContactGroupCount.objects.using(using)
            .filter(group__in={c.group_id for c in campaigns})
            .values("group_id")
            .annotate(total=Sum("count"))
        )
        by_group = {c["group_id"]: c["total"] for c in group_counts}

        for campaign in campaigns:
            campaign._event_count = by_campaign.get(campaign.id, 0)
            campaign._contact_count = by_group.get(campaign.group_id, 0)

    def get_event_count(self) -> int:
        if hasattr(self, "_event_count"):
            return self._event_count

        return self.get_events().count()

    def get_contact_count(self) -> int:
        if hasattr(self, "_contact_count"):
            return self._contact_count

        return self.group.get_member_count()

    def as_json(self, context=None) -> dict:
        """
        Internal API shape, consumed by the temba-campaign-list component. Event and group-member counts are
        bulk-loaded by the list endpoint via prefetch_list_counts.
        """

        return {
            "uuid": str(self.uuid),
            "name": self.name,
            "group": {"uuid": str(self.group.uuid), "name": self.group.name},
            "events": self.get_event_count(),
            "contacts": self.get_contact_count(),
            "created_on": self.created_on.isoformat(),
            "modified_on": self.modified_on.isoformat(),
        }

    def as_export_def(self):
        """
        The definition of this campaign for export. Note this only includes references to the dependent
        flows which will be exported separately.
        """
        events = []

        for event in self.events.filter(deleted_on=None).order_by("flow__uuid"):
            event_definition = {
                "uuid": str(event.uuid),
                "offset": event.offset,
                "unit": event.unit,
                "event_type": event.event_type,
                "delivery_hour": event.delivery_hour,
                "relative_to": dict(label=event.relative_to.name, key=event.relative_to.key),  # TODO should be key/name
                "start_mode": event.start_mode,
            }

            # only include the flow definition for standalone flows
            if event.event_type == CampaignEvent.TYPE_FLOW:
                event_definition["flow"] = event.flow.as_export_ref()

            # include the translations and base language for message flows
            elif event.event_type == CampaignEvent.TYPE_MESSAGE:
                event_definition["message"] = {lang: t["text"] for lang, t in event.translations.items()}
                event_definition["base_language"] = event.base_language

            events.append(event_definition)

        return {
            "uuid": str(self.uuid),
            "name": self.name,
            "group": self.group.as_export_ref(),
            "events": events,
        }

    def delete(self):
        """
        Deletes this campaign completely
        """

        delete_in_batches(self.events.all())

        super().delete()

    def soft_delete(self, user):
        self.deleted_on = timezone.now()
        self.modified_by = user
        self.modified_on = timezone.now()
        self.save(update_fields=("deleted_on", "modified_by", "modified_on"))

        for event in self.get_events():
            event.soft_delete(user)

    class Meta:
        verbose_name = _("Campaign")
        verbose_name_plural = _("Campaigns")


class CampaignEvent(UUIDMixin, CreatedByMixin, ModifiedByMixin, DeletedOnMixin):
    """
    An event within a campaign that can send a message to a contact or start them in a flow
    """

    TYPE_FLOW = "F"
    TYPE_MESSAGE = "M"
    TYPE_CHOICES = ((TYPE_FLOW, "Flow Event"), (TYPE_MESSAGE, "Message Event"))

    STATUS_SCHEDULING = "S"
    STATUS_READY = "R"
    STATUS_CHOICES = ((STATUS_SCHEDULING, _("Scheduling")), (STATUS_READY, _("Ready")))

    UNIT_MINUTES = "M"
    UNIT_HOURS = "H"
    UNIT_DAYS = "D"
    UNIT_WEEKS = "W"
    UNIT_CHOICES = (
        (UNIT_MINUTES, _("Minutes")),
        (UNIT_HOURS, _("Hours")),
        (UNIT_DAYS, _("Days")),
        (UNIT_WEEKS, _("Weeks")),
    )

    MODE_INTERRUPT = "I"
    MODE_SKIP = "S"
    MODE_PASSIVE = "P"
    START_MODES_CHOICES = ((MODE_INTERRUPT, "Interrupt"), (MODE_SKIP, "Skip"), (MODE_PASSIVE, "Passive"))

    campaign = models.ForeignKey(Campaign, on_delete=models.PROTECT, related_name="events")
    event_type = models.CharField(max_length=1, choices=TYPE_CHOICES, default=TYPE_FLOW)
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, default=STATUS_READY)
    fire_version = models.IntegerField(default=0)  # updated when the scheduling values below are changed

    # the schedule: a datetime field and an offset
    relative_to = models.ForeignKey(ContactField, on_delete=models.PROTECT, related_name="campaign_events")
    offset = models.IntegerField(default=0)  # offset from that date value (positive is after, negative is before)
    unit = models.CharField(max_length=1, choices=UNIT_CHOICES, default=UNIT_DAYS)  # the unit for the offset
    delivery_hour = models.IntegerField(default=-1)  # can also specify the hour during the day

    # the content: either a flow or message translations
    flow = models.ForeignKey(Flow, on_delete=models.PROTECT, related_name="campaign_events", null=True, blank=True)
    translations = models.JSONField(null=True)  # text, attachments and quick replies by language
    base_language = models.CharField(max_length=3, null=True)  # ISO-639-3
    template = models.ForeignKey("templates.Template", null=True, blank=True, on_delete=models.PROTECT)
    template_variables = ArrayField(models.TextField(), null=True, blank=True)

    # what should happen to other runs when this event is triggered
    start_mode = models.CharField(max_length=1, choices=START_MODES_CHOICES, default=MODE_INTERRUPT)

    @classmethod
    def get_invalid_import_attrs(cls, definition: dict) -> list:
        """
        Gets the attributes of an event definition being imported which are invalid
        """

        def is_int(v, lo, hi) -> bool:
            return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi

        relative_to = definition.get("relative_to")
        event_type = definition.get("event_type")
        invalid = []

        if not (
            isinstance(relative_to, dict)
            and isinstance(relative_to.get("key"), str)
            and (relative_to["key"] in ("created_on", "last_seen_on") or ContactField.is_valid_key(relative_to["key"]))
            and isinstance(relative_to.get("label", ""), (str, type(None)))
        ):
            invalid.append("relative_to")
        if event_type not in (cls.TYPE_FLOW, cls.TYPE_MESSAGE):
            invalid.append("event_type")
        if not is_int(definition.get("offset"), -(2**31), 2**31 - 1):
            invalid.append("offset")
        if definition.get("unit") not in {c[0] for c in cls.UNIT_CHOICES}:
            invalid.append("unit")
        if not is_int(definition.get("delivery_hour"), -1, 23):
            invalid.append("delivery_hour")
        if definition.get("start_mode", cls.MODE_INTERRUPT) not in {c[0] for c in cls.START_MODES_CHOICES}:
            invalid.append("start_mode")

        if event_type == cls.TYPE_MESSAGE:
            if not cls._is_valid_import_message(definition.get("message")):
                invalid.append("message")
            if not isinstance(definition.get("base_language", ""), (str, type(None))):
                invalid.append("base_language")
        elif event_type == cls.TYPE_FLOW:
            flow_ref = definition.get("flow")
            if not isinstance(flow_ref, dict) or not isinstance(flow_ref.get("uuid"), str):
                invalid.append("flow")

        return invalid

    @staticmethod
    def _is_valid_import_message(message) -> bool:
        # a message is a dict of language codes to text, or text, which may be such a dict encoded as JSON
        if isinstance(message, str):
            try:
                decoded = json.loads(message)
            except ValueError:
                return bool(message)

            if not isinstance(decoded, dict):
                return bool(message)
            message = decoded

        return (
            isinstance(message, dict)
            and len(message) > 0
            and all(isinstance(t, str) for t in message.values())
            and all(lang == "base" or languages.get_name(lang) for lang in message.keys())
        )

    @classmethod
    def create_message_event(
        cls,
        org,
        user,
        campaign,
        relative_to,
        offset,
        unit,
        translations: dict[str, dict],
        *,
        base_language: str,
        delivery_hour=-1,
        start_mode=MODE_INTERRUPT,
        template=None,
        template_variables=(),
    ):
        assert campaign.org == org, "org mismatch"
        assert base_language and languages.get_name(base_language), f"{base_language} is not a valid language code"
        assert base_language in translations, "no translation for base language"

        if relative_to.value_type != ContactField.TYPE_DATETIME:
            raise ValueError(
                f"Contact fields for CampaignEvents must have a datetime type, got {relative_to.value_type}."
            )

        return cls.objects.create(
            campaign=campaign,
            relative_to=relative_to,
            offset=offset,
            unit=unit,
            event_type=cls.TYPE_MESSAGE,
            translations=translations,
            base_language=base_language,
            delivery_hour=delivery_hour,
            start_mode=start_mode,
            template=template,
            template_variables=list(template_variables) if template_variables else None,
            created_by=user,
            modified_by=user,
        )

    @classmethod
    def create_flow_event(
        cls, org, user, campaign, relative_to, offset, unit, flow, delivery_hour=-1, start_mode=MODE_INTERRUPT
    ):
        if campaign.org != org:
            raise ValueError("Org mismatch")

        if relative_to.value_type != ContactField.TYPE_DATETIME:
            raise ValueError(
                f"Contact fields for CampaignEvents must have a datetime type, got '{relative_to.value_type}'."
            )

        return cls.objects.create(
            campaign=campaign,
            relative_to=relative_to,
            offset=offset,
            unit=unit,
            event_type=cls.TYPE_FLOW,
            flow=flow,
            start_mode=start_mode,
            delivery_hour=delivery_hour,
            created_by=user,
            modified_by=user,
        )

    _hour_displays = None  # lazily built {hour: display} cache for as_json

    @classmethod
    def get_hour_display(cls, hour: int) -> str:
        if cls._hour_displays is None:
            cls._hour_displays = dict(cls.get_hour_choices())
        return cls._hour_displays[hour]

    @classmethod
    def get_hour_choices(cls):
        hours = [(-1, "during the same hour"), (0, "at Midnight")]
        period = "a.m."
        for i in range(1, 24):
            hour = i
            if i >= 12:
                period = "p.m."
                if i > 12:
                    hour -= 12
            hours.append((i, "at %s:00 %s" % (hour, period)))
        return hours

    @property
    def name(self):
        return f"{self.campaign.name} ({self.offset_display} {self.relative_to.name})"

    def get_message(self, contact=None) -> dict:
        """
        For message type events returns the message translation
        """
        assert self.event_type == self.TYPE_MESSAGE, "can only call get_message on message type events"

        translation = None
        if contact and contact.language and contact.language in self.translations:
            translation = self.translations[contact.language]

        if not translation:
            translation = self.translations[self.base_language]

        return translation

    def get_offset(self) -> timedelta:
        """
        Converts offset and unit into a timedelta object
        """

        if self.unit == self.UNIT_MINUTES:
            return timedelta(minutes=self.offset)
        if self.unit == self.UNIT_HOURS:
            return timedelta(hours=self.offset)
        elif self.unit == self.UNIT_DAYS:
            return timedelta(days=self.offset)
        elif self.unit == self.UNIT_WEEKS:
            return timedelta(days=7 * self.offset)

    @property
    def offset_display(self):
        """
        Returns the offset and units as a human readable string
        """
        count = abs(self.offset)
        if self.offset < 0:
            if self.unit == "M":
                return ngettext("%d minute before", "%d minutes before", count) % count
            elif self.unit == "H":
                return ngettext("%d hour before", "%d hours before", count) % count
            elif self.unit == "D":
                return ngettext("%d day before", "%d days before", count) % count
            elif self.unit == "W":
                return ngettext("%d week before", "%d weeks before", count) % count
        elif self.offset > 0:
            if self.unit == "M":
                return ngettext("%d minute after", "%d minutes after", count) % count
            elif self.unit == "H":
                return ngettext("%d hour after", "%d hours after", count) % count
            elif self.unit == "D":
                return ngettext("%d day after", "%d days after", count) % count
            elif self.unit == "W":
                return ngettext("%d week after", "%d weeks after", count) % count
        else:
            return _("on")

    def as_json(self) -> dict:
        """
        Internal shape consumed by the temba-campaign-events component: the schedule definition (anchor field,
        offset and delivery hour) rather than a computed time, plus the content and fire count.
        """

        definition = {
            "uuid": str(self.uuid),
            "type": "message" if self.event_type == self.TYPE_MESSAGE else "flow",
            "status": "scheduling" if self.status == self.STATUS_SCHEDULING else "ready",
            "offset": self.offset,
            "unit": self.unit,
            "offset_display": str(self.offset_display),
            "relative_to": {
                "key": self.relative_to.key,
                "name": self.relative_to.name,
                "system": self.relative_to.is_system,
            },
            "count": self.get_fire_count(),
            "edit_url": reverse("campaigns.campaignevent_update", args=[self.uuid]),
            "delete_url": reverse("campaigns.campaignevent_delete", args=[self.uuid]),
            "fires_url": reverse("campaigns.campaignevent_fires", args=[self.uuid]),
        }

        # events on minute/hour offsets fire relative to the anchor time, so only day/week events carry an hour
        if self.delivery_hour >= 0:
            definition["delivery_hour_display"] = self.get_hour_display(self.delivery_hour)

        if self.event_type == self.TYPE_FLOW:
            definition["flow"] = {
                **self.flow.as_export_ref(),
                "url": reverse("flows.flow_editor", args=[self.flow.uuid]),
            }
        else:
            # tolerate legacy rows with missing translations so one bad event can't block the whole schedule
            translation = (self.translations or {}).get(self.base_language) or {}
            definition["message"] = translation.get("text", "")

        return definition

    def schedule_async(self):
        self.delete_fire_counts()  # new counts will be created with new fire version

        self.fire_version += 1
        self.status = self.STATUS_SCHEDULING
        self.save(update_fields=("fire_version", "status"))

        on_transaction_commit(lambda: mailroom.get_client().campaign_schedule(self.campaign.org, self))

    def get_recent_fires(self) -> list[dict]:
        r = get_valkey_connection()
        key = f"recent_campaign_fires:{self.id}"

        # fetch members of the sorted set from valkey and save as tuples of (contact_id, time, skipped) - members are
        # <rand>|<contact_id> for fires, with a trailing |skipped for contacts the point was skipped for
        contact_ids = set()
        raw = []
        for member, score in r.zrange(key, start=0, end=-1, desc=True, withscores=True):
            rand, contact_id, *flags = member.decode().split("|")
            contact_ids.add(int(contact_id))
            raw.append((int(contact_id), datetime.fromtimestamp(score, tzone.utc), "skipped" in flags))

        # lookup all the referenced contacts
        contacts_by_id = {c.id: c for c in self.campaign.org.contacts.filter(id__in=contact_ids, deleted_on=None)}

        # if contact still exists, include in results
        recent = []
        for contact_id, time, skipped in raw:
            if contact := contacts_by_id.get(contact_id):
                recent.append({"contact": contact, "time": time, "skipped": skipped})

        return recent

    def get_fire_count(self) -> int:
        if hasattr(self, "_fire_count"):  # use prefetched value if available
            return self._fire_count

        return self.campaign.org.counts.filter(scope=f"campfires:{self.id}:{self.fire_version}").sum()

    def delete_fire_counts(self):
        self.campaign.org.counts.filter(scope__startswith=f"campfires:{self.id}:").delete()

    def soft_delete(self, user):
        """
        Soft deletes this event and deletes its fire counts
        """

        self.deleted_on = timezone.now()
        self.modified_by = user
        self.save(update_fields=("deleted_on", "modified_by", "modified_on"))

        self.delete_fire_counts()

    def __repr__(self):
        return f"<Event: id={self.id} relative_to={self.relative_to.key} offset={self.get_offset()}>"

    class Meta:
        verbose_name = _("Campaign Event")
        verbose_name_plural = _("Campaign Events")
