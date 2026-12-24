import json
import logging
from abc import ABCMeta
from collections import defaultdict
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from enum import Enum
from typing import NamedTuple

import iso8601
import phonenumbers
import requests
from django_countries.fields import CountryField
from django_valkey import get_valkey_connection
from phonenumbers import NumberParseException
from twilio.base.exceptions import TwilioRestException

from django.conf import settings
from django.contrib.humanize.templatetags.humanize import intcomma
from django.contrib.postgres.fields import ArrayField
from django.db import connection, models
from django.db.models import Q
from django.template import Engine
from django.urls import re_path
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from temba import mailroom
from temba.orgs.models import BaseTally, DependencyMixin, Org
from temba.utils import dynamo, on_transaction_commit, redact
from temba.utils.models import (
    DeletedOnMixin,
    JSONAsTextField,
    LegacyIDMixin,
    OrgAsset,
    UUIDMixin,
    delete_in_batches,
    generate_uuid,
)
from temba.utils.text import generate_secret

logger = logging.getLogger(__name__)

# a channel's state in courier's outgoing message queue (gocommon's queues.MsgsV2) and its field set by a pause
COURIER_QUEUE_STATE_KEY = "{msgs}:ch:%s"
COURIER_QUEUE_PAUSED_FIELD = "paused_until"


@dataclass
class ConfigUI:
    """
    Parameterized configuration view for a channel type.
    """

    @dataclass
    class Endpoint:
        """
        Courier (messages) or mailroom (IVR) endpoint that the user needs to configure on the other side.
        """

        label: str
        help: str = ""
        courier: str = None
        mailroom: str = None
        roles: tuple[str] = ()

        def get_url(self, channel) -> str:
            if self.courier is not None:
                return channel.courier_url(self.courier)

            return f"https://{channel.callback_domain}/mr/ivr/c/{channel.uuid}/{self.mailroom}"

    blurb: str = None
    endpoints: tuple[Endpoint] = ()
    show_secret: bool = False
    show_public_ips: bool = False

    def get_used_endpoints(self, channel) -> list:
        """
        Gets the endpoints used by the given channel based on its roles.
        """
        return [e for e in self.endpoints if not e.roles or set(channel.role) & set(e.roles)]


class ChannelType(metaclass=ABCMeta):
    """
    Base class for all dynamic channel types
    """

    class Category(Enum):
        PHONE = 1
        SOCIAL_MEDIA = 2
        API = 4

    code = None  # DB code and lowercased to create courier URLs
    slug = None  # set automatically
    name = None  # display name
    category = None

    unique_addresses = False

    # other words people search for this type by in the new channel picker, e.g. the protocol it connects with
    search_terms = ()

    # max messages per second set on new channels of this type which aren't given their own value, if not the default
    tps = None

    schemes = None
    available_timezones = None
    recommended_timezones = None

    claim_blurb = None
    claim_view = None
    claim_view_kwargs = None

    # the configuration UI - only channel types that aren't configured automatically need this
    config_ui = None

    update_form = None

    # additional read page content menu items
    menu_items = ()

    # Whether this channel should be activated in the a celery task, useful to turn off if there's a chance for errors
    # during activation. Channels should make sure their claim view is non-atomic if a callback will be involved
    async_activation = True

    # whether channels of this type have logs of their traffic with an external provider
    has_logs = True

    # whether mailroom can check that the provider is still sending channels of this type their messages
    has_webhook_check = False

    # used for anonymizing logs
    redact_request_keys = ()
    redact_response_keys = ()

    # the kind of templates channels of this type have, if any, which mailroom syncs from the provider
    template_type: str = None

    def is_available_to(self, org, user):
        """
        Determines whether this channel type is available to the given user considering the region and when not considering region, e.g. check timezone
        """

        region_ignore_visible = True
        region_aware_visible = True

        if self.available_timezones is not None:
            region_aware_visible = org.timezone and str(org.timezone) in self.available_timezones

        return region_aware_visible, region_ignore_visible

    def is_recommended_to(self, org, user):
        """
        Determines whether this channel type is recommended to the given user.
        """
        if self.recommended_timezones is not None:
            return org.timezone and str(org.timezone) in self.recommended_timezones
        else:
            return False

    @property
    def icon(self):
        return f"channel_{self.code.lower()}"

    @property
    def picker_category(self) -> str | None:
        """
        The group this type is listed under in the new channel picker
        """
        return {
            ChannelType.Category.SOCIAL_MEDIA: "social",
            ChannelType.Category.PHONE: "phone",
            ChannelType.Category.API: "api",
        }.get(self.category)

    def get_claim_blurb(self):
        """
        Gets the blurb which introduces the type above its claim form
        """
        return Engine.get_default().from_string(self.claim_blurb)

    @classmethod
    def courier_path(cls, channel_uuid, action: str) -> str:
        """
        Gets the path on which courier handles the given action for a channel of this type.
        """
        return f"/c/{cls.code.lower()}/{channel_uuid}/{action}"

    def get_urls(self):
        """
        Returns all the URLs this channel exposes to Django, the URL should be relative.
        """
        if self.claim_view is None:
            return []
        return [self.get_claim_url()]

    def get_claim_url(self):
        """
        Gets the URL/view configuration for this channel types's claim page
        """
        claim_view_kwargs = self.claim_view_kwargs if self.claim_view_kwargs else {}
        claim_view_kwargs["channel_type"] = self
        return re_path(r"^claim/$", self.claim_view.as_view(**claim_view_kwargs), name="claim")

    def get_update_form(self):
        if self.update_form is None:
            from .views import UpdateChannelForm

            return UpdateChannelForm
        return self.update_form

    def check_credentials(self, config: dict) -> bool:
        """
        Called to check the credentials passed are valid
        """
        return True

    def activate(self, channel):
        """
        Called when a channel of this type has been created. Can be used to setup things like callbacks required by the
        channel.
        """

    def deactivate(self, channel):
        """
        Called when a channel of this type has been deleted. Can be used to cleanup things like callbacks which were
        used by the channel.
        """

    def activate_trigger(self, trigger):
        """
        Called when a trigger that is bound to a channel of this type is being created or restored.
        """

    def deactivate_trigger(self, trigger):
        """
        Called when a trigger that is bound to a channel of this type is being deleted.
        """

    def get_config_ui_context(self, channel) -> dict:
        """
        Context for the config UI if a custom template is provided
        """
        return {"channel": channel}

    def get_redact_values(self, channel) -> tuple:
        """
        Gets the values to redact from logs
        """
        return ()

    def get_error_ref_url(self, channel, code: str) -> str:
        """
        Resolves an error code from a channel log into a docs URL for that error.
        """

    def __str__(self):
        return self.name


def _get_default_channel_scheme():
    return ["tel"]


class Channel(LegacyIDMixin, OrgAsset, DeletedOnMixin, DependencyMixin):
    """
    Notes:
        - we want to reuse keys as much as possible (2018-10-11)
        - prefixed keys are legacy and should be avoided (2018-10-11)
    """

    # keys for various config options stored in the channel config dict
    CONFIG_BASE_URL = "base_url"
    CONFIG_SEND_URL = "send_url"

    CONFIG_USERNAME = "username"
    CONFIG_PASSWORD = "password"
    CONFIG_KEY = "key"
    CONFIG_API_ID = "api_id"
    CONFIG_API_KEY = "api_key"
    CONFIG_USE_NATIONAL = "use_national"

    # how many days of daily counts the list view's activity sparkline shows - matches Flow.ACTIVITY_SERIES_DAYS
    ACTIVITY_SERIES_DAYS = 14

    DEFAULT_TPS = 10

    # channels sending fewer messages per second than this are flagged as slow, and at or under the very slow limit as
    # very slow
    SLOW_TPS = 10
    VERY_SLOW_TPS = 1

    # channels failing at least this fraction of their most recent messages are degraded, and at least the unhealthy
    # rate unhealthy, judging by at least the minimum number of messages so that the rate means something - or fewer
    # once enough of them have failed, so that a new channel failing everything isn't left looking like it's waiting
    FAILURE_RATE_DEGRADED = 0.1
    FAILURE_RATE_UNHEALTHY = 0.5
    FAILURE_RATE_MIN_SENT = 20
    FAILURE_RATE_MIN_FAILED = 3
    FAILURE_RATE_RECENT_DAYS = 7  # how far back is read for every channel at once, and further only for those short

    # a failing channel which has sent at least this many messages today, failing fewer of them than the degraded rate,
    # is recovering, as failures follow their sends within minutes rather than days
    RECOVERING_MIN_SENT = 20

    # a channel which receives nothing for more than this many days, after receiving on most of the baseline days up to
    # then, has gone quiet. The minimum lets in weekday-only channels, and the silence needed rides out a long weekend.
    QUIET_DAYS = 4
    QUIET_BASELINE_DAYS = 14
    QUIET_BASELINE_MIN_DAYS = 9
    QUIET_RECENT_DAYS = 30

    # speed only matters when sending to a lot of contacts, so it's only flagged for workspaces with more than this
    SPEED_MIN_CONTACTS = 50_000
    CONFIG_ENCODING = "encoding"
    CONFIG_PAGE_NAME = "page_name"

    CONFIG_AUTH_TOKEN = "auth_token"
    CONFIG_SECRET = "secret"
    CONFIG_CHANNEL_ID = "channel_id"
    CONFIG_CHANNEL_MID = "channel_mid"
    CONFIG_FCM_ID = "FCM_ID"
    CONFIG_RP_HOSTNAME_OVERRIDE = "rp_hostname_override"
    CONFIG_CALLBACK_DOMAIN = "callback_domain"
    CONFIG_ACCOUNT_SID = "account_sid"
    CONFIG_APPLICATION_SID = "application_sid"
    CONFIG_NUMBER_SID = "number_sid"

    CONFIG_MAX_CONCURRENT_CALLS = "max_concurrent_calls"
    CONFIG_ALLOW_INTERNATIONAL = "allow_international"
    CONFIG_MACHINE_DETECTION = "machine_detection"

    ENCODING_DEFAULT = "D"  # we just pass the text down to the endpoint
    ENCODING_SMART = "S"  # we try simple substitutions to GSM7 then go to unicode if it still isn't GSM7
    ENCODING_UNICODE = "U"  # we send everything as unicode
    ENCODING_CHOICES = (
        (ENCODING_DEFAULT, _("Default Encoding")),
        (ENCODING_SMART, _("Smart Encoding")),
        (ENCODING_UNICODE, _("Unicode Encoding")),
    )

    # scopes of the daily channel message tallies, without their @<day> suffix
    TALLY_TEXT_IN = "text:in"
    TALLY_TEXT_OUT = "text:out"
    TALLY_VOICE_IN = "voice:in"
    TALLY_VOICE_OUT = "voice:out"
    TALLY_MSG_SCOPES = (TALLY_TEXT_IN, TALLY_TEXT_OUT, TALLY_VOICE_IN, TALLY_VOICE_OUT)
    TALLY_TEXT_FAILED = "text:failed"  # the text:out which failed, counted on the day they were created
    TALLY_RETENTION_DAYS = 365  # daily tallies are trimmed after a while, so how far back they can be relied on

    # scopes of the daily channel call tallies, which aren't messages so aren't in TALLY_MSG_SCOPES
    TALLY_CALLS_IN = "calls:in"
    TALLY_CALLS_OUT = "calls:out"

    # the role types for our channels
    ROLE_SEND = "S"
    ROLE_RECEIVE = "R"
    ROLE_CALL = "C"
    ROLE_ANSWER = "A"
    ROLE_USSD = "U"
    DEFAULT_ROLE = ROLE_SEND + ROLE_RECEIVE

    CONTENT_TYPE_URLENCODED = "urlencoded"
    CONTENT_TYPE_JSON = "json"
    CONTENT_TYPE_XML = "xml"
    CONTENT_TYPES = {
        CONTENT_TYPE_URLENCODED: "application/x-www-form-urlencoded",
        CONTENT_TYPE_JSON: "application/json",
        CONTENT_TYPE_XML: "text/xml; charset=utf-8",
    }
    CONTENT_TYPE_CHOICES = (
        (CONTENT_TYPE_URLENCODED, _("URL Encoded - application/x-www-form-urlencoded")),
        (CONTENT_TYPE_JSON, _("JSON - application/json")),
        (CONTENT_TYPE_XML, _("XML - text/xml; charset=utf-8")),
    )

    SIMULATOR_CHANNEL = {
        "uuid": "440099cf-200c-4d45-a8e7-4a564f4a0e8b",
        "name": "Simulator Channel",
        "address": "+18005551212",
        "schemes": ["tel"],
        "roles": ["send"],
    }

    org_limit_key = Org.LIMIT_CHANNELS

    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="channels", null=True)
    channel_type = models.CharField(max_length=3)
    name = models.CharField(max_length=64)
    address = models.CharField(verbose_name=_("Address"), max_length=255, blank=True, null=True)

    country = CountryField(verbose_name=_("Country"), null=True, blank=True)

    config = models.JSONField(default=dict)
    schemes = ArrayField(models.CharField(max_length=16), default=_get_default_channel_scheme)
    role = models.CharField(max_length=4, default=DEFAULT_ROLE)
    tps = models.PositiveIntegerField(default=DEFAULT_TPS)
    is_enabled = models.BooleanField(default=True)

    # the latest state of each kind of sync, keyed by kind, e.g. "templates", which only mailroom writes
    sync_state = models.JSONField(default=dict)

    # Android relayer specific fields
    claim_code = models.CharField(max_length=16, blank=True, null=True, unique=True)
    secret = models.CharField(max_length=64, blank=True, null=True, unique=True)
    device = models.CharField(max_length=255, null=True, blank=True)
    os = models.CharField(max_length=255, null=True, blank=True)
    last_seen = models.DateTimeField(null=True)

    @classmethod
    def create(
        cls,
        org,
        user,
        country,
        channel_type,
        name=None,
        address=None,
        config=None,
        role=DEFAULT_ROLE,
        schemes=None,
        **kwargs,
    ):
        if isinstance(channel_type, str):
            channel_type = cls.get_type_from_code(channel_type)

        if schemes:
            if channel_type.schemes and not set(channel_type.schemes).intersection(schemes):
                raise ValueError("Channel type '%s' cannot support schemes %s" % (channel_type, schemes))
        else:
            schemes = channel_type.schemes

        if not schemes:
            raise ValueError("Cannot create channel without schemes")

        if country and schemes[0] not in ["tel", "whatsapp"]:
            raise ValueError("Only channels handling phone numbers can be country specific")

        if config is None:
            config = {}

        create_args = dict(
            org=org,
            country=country,
            channel_type=channel_type.code,
            name=name or address,
            address=address,
            config=config,
            role=role,
            schemes=schemes,
            created_by=user,
            modified_by=user,
        )
        create_args.update(kwargs)

        if create_args.get("tps") is None:
            create_args["tps"] = channel_type.tps or cls.DEFAULT_TPS

        assert create_args["tps"] > 0, "channel TPS must be positive"

        if "uuid" not in create_args:
            create_args["uuid"] = generate_uuid()

        channel = cls.objects.create(**create_args)

        if channel_type.async_activation:
            on_transaction_commit(lambda: channel_type.activate(channel))
        else:
            try:
                channel_type.activate(channel)

            except Exception as e:
                # soft delete our channel, raise error upwards
                channel.soft_delete(user, interrupt=False)
                raise e

        return channel

    @classmethod
    def get_type_from_code(cls, code):
        from .types import TYPES

        try:
            return TYPES[code]
        except KeyError:  # pragma: no cover
            raise ValueError("Unrecognized channel type code: %s" % code)

    @classmethod
    def get_types(cls):
        from .types import TYPES

        return TYPES.values()

    @property
    def type(self) -> ChannelType:
        return self.get_type_from_code(self.channel_type)

    def refresh_templates(self) -> bool:
        """
        Syncs this channel's templates from its provider through mailroom, returning whether it succeeded. Mailroom
        records a failed fetch on the channel itself, and another sync already running counts as success.
        """
        try:
            mailroom.get_client().channel_sync_templates(self.org, self)
        except mailroom.RequestException as e:
            if e.response.status_code == 409:
                return True
            if e.response.status_code != 422:
                logger.warning(f"error syncing templates for channel #{self.id}: {e}")
            return False
        except requests.RequestException as e:
            logger.warning(f"error syncing templates for channel #{self.id}: {e}")
            return False
        return True

    @classmethod
    def add_authenticated_external_channel(
        cls,
        org,
        user,
        country,
        phone_number,
        username,
        password,
        channel_type,
        url,
        role=DEFAULT_ROLE,
        extra_config=None,
    ):
        try:
            parsed = phonenumbers.parse(phone_number, None)
            phone = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL)
        except Exception:
            # this is a shortcode, just use it plain
            phone = phone_number

        config = dict(username=username, password=password, send_url=url)
        if extra_config:
            config.update(extra_config)

        return Channel.create(
            org, user, country, channel_type, name=phone, address=phone_number, config=config, role=role
        )

    @classmethod
    def add_config_external_channel(
        cls,
        org,
        user,
        country,
        address,
        channel_type,
        config,
        role=DEFAULT_ROLE,
        schemes=("tel",),
        name=None,
        tps=None,
    ):
        return Channel.create(
            org,
            user,
            country,
            channel_type,
            name=name or address[:64],
            address=address,
            config=config,
            role=role,
            schemes=schemes,
            tps=tps,
        )

    @classmethod
    def generate_secret(cls, length=64):
        """
        Generates a secret value used for command signing
        """
        code = generate_secret(length)
        while cls.objects.filter(secret=code):  # pragma: no cover
            code = generate_secret(length)
        return code

    @property
    def is_android(self) -> bool:
        """
        Is this an Android channel
        """
        from .types.android.type import AndroidType

        return self.channel_type == AndroidType.code

    @property
    def callback_domain(self):
        """
        Returns the domain to use for callbacks, this can be channel specific if set on the config, otherwise the brand domain
        """
        callback_domain = self.config.get(Channel.CONFIG_CALLBACK_DOMAIN)

        if callback_domain:
            return callback_domain
        else:
            return self.org.get_brand_domain()

    def courier_url(self, action: str) -> str:
        """
        Gets the URL on which courier handles the given action for this channel
        """
        return f"https://{self.callback_domain}{self.type.courier_path(self.uuid, action)}"

    @property
    def can_check_webhook(self) -> bool:
        return self.type.has_webhook_check and self.is_enabled and self.ROLE_RECEIVE in self.role

    def supports_ivr(self):
        return Channel.ROLE_CALL in self.role or Channel.ROLE_ANSWER in self.role

    def get_address_display(self, e164=False):
        from temba.contacts.models import URN

        if not self.address:
            return ""

        if self.address and URN.TEL_SCHEME in self.schemes and self.country:
            # assume that a number not starting with + is a short code and return as is
            if self.address[0] != "+":
                return self.address

            try:
                normalized = phonenumbers.parse(self.address, str(self.country))
                fmt = phonenumbers.PhoneNumberFormat.E164 if e164 else phonenumbers.PhoneNumberFormat.INTERNATIONAL
                return phonenumbers.format_number(normalized, fmt)
            except NumberParseException:  # pragma: needs cover
                # the number may be alphanumeric in the case of short codes
                pass

        elif URN.FACEBOOK_SCHEME in self.schemes:
            return "%s (%s)" % (self.config.get(Channel.CONFIG_PAGE_NAME, self.name), self.address)

        elif self.channel_type == "WAC":
            return "%s (%s)" % (self.config.get("wa_number", ""), self.config.get("wa_verified_name", self.name))

        return self.address

    @cached_property
    def last_templates_sync(self) -> "TemplatesSync | None":
        """
        Gets the latest sync of this channel's templates from its provider
        """
        state = self.sync_state.get("templates")
        return TemplatesSync.from_json(state) if state else None

    @cached_property
    def last_sync(self) -> "AndroidSync | None":
        """
        Gets the latest sync of this Android channel's phone
        """
        state = self.sync_state.get("android")
        return AndroidSync.from_json(state) if state else None

    @cached_property
    def webhook_problem(self) -> "WebhookProblem | None":
        """
        Gets what mailroom last found wrong with how this channel is connected to its provider, if anything
        """
        return WebhookProblem.from_json(self.sync_state.get("webhook") or {})

    def get_sync_history(self, limit: int = 20) -> list["AndroidSync"]:
        """
        Gets the latest syncs of this Android channel's phone, newest first, from the history mailroom keeps of them
        """
        syncs, after_sk = [], None

        # a channel can be moved between workspaces, and its syncs in another workspace aren't this one's business, so
        # we keep paging past those until we have enough of this one's
        while True:
            items, _, after_sk = dynamo.merged_page_query(
                dynamo.MAIN, [f"cha#{self.uuid}"], desc=True, limit=limit, after_sk=after_sk
            )
            syncs.extend(AndroidSync.from_json(i["Data"]) for i in items if i["OrgID"] == self.org_id)

            if len(syncs) >= limit or not after_sk:
                return syncs[:limit]

    def is_new(self):
        # is this channel newer than an hour
        return self.created_on > timezone.now() - timedelta(hours=1) or not self.last_sync

    def is_sync_delayed(self) -> bool:
        """
        Whether this Android channel's phone hasn't synced for over an hour, so isn't getting messages to send or
        reporting ones it got
        """
        last_sync = self.last_sync if self.is_android else None
        return bool(last_sync) and not self.is_new() and timezone.now() - last_sync.synced_on > timedelta(hours=1)

    WAITING_NOTE = _("Nothing has been received from the provider yet.")

    def _can_wait(self) -> bool:
        # only a channel set up on the provider's side can be waiting for that to work
        return bool(self.type.config_ui) and self.ROLE_RECEIVE in self.role

    def is_waiting(self) -> bool:
        """
        Whether this channel is set up on the provider's side but hasn't received anything yet, whatever else is wrong
        """
        return self._can_wait() and not self.has_received()

    def is_send_paused(self) -> bool:
        """
        Whether courier has paused sending on this channel because its provider can't take more messages
        """
        return bool(self._get_send_paused([self]))

    def has_received(self) -> bool:
        """
        Whether this channel has received any messages since it was added, i.e. whether its setup on the provider's side
        is working - remembered, as both judging its health and saying it's waiting can ask
        """
        if "_has_received" not in self.__dict__:
            self.__dict__["_has_received"] = bool(self._get_received([self]))
        return self.__dict__["_has_received"]

    def get_recent_failures(self) -> "RecentFailures | None":
        """
        How many of its most recent text messages this channel has failed to send, and how many of today's, or None if
        it hasn't sent enough to judge
        """
        return self._get_recent_failures([self]).get(self.id)

    def get_quiet_since(self) -> date | None:
        """
        The day this channel last received anything if it has gone quiet since, i.e. stopped receiving after doing so on
        most days, or None if it hasn't
        """
        return self._get_quiet_since([self]).get(self.id)

    @cached_property
    def health(self) -> "ChannelHealth":
        """
        Whether this channel is working, judged by the first thing found wrong with it
        """
        return self._judge_health(
            self.is_send_paused, self.get_recent_failures, self.get_quiet_since, self.has_received
        )

    @classmethod
    def prefetch_health(cls, channels):
        """
        Prefetches the health of the given channels with a few reads for all of them, rather than a few for each
        """
        channels = [c for c in channels if "health" not in c.__dict__]
        enabled = [c for c in channels if c.is_enabled]

        paused = cls._get_send_paused(enabled)
        failures = cls._get_recent_failures([c for c in enabled if cls.ROLE_SEND in c.role])
        quiet = cls._get_quiet_since([c for c in enabled if cls.ROLE_RECEIVE in c.role])
        received = cls._get_received([c for c in enabled if c.type.config_ui and cls.ROLE_RECEIVE in c.role])

        for c in channels:
            c.__dict__["health"] = c._judge_health(
                lambda c=c: c.id in paused,
                lambda c=c: failures.get(c.id),
                lambda c=c: quiet.get(c.id),
                lambda c=c: c.id in received,
            )

    def _judge_health(self, is_send_paused, get_recent_failures, get_quiet_since, has_received) -> "ChannelHealth":
        """
        Judges this channel's health from the given lookups of its inputs, called only as each is needed
        """
        H = ChannelHealth

        # a disabled channel isn't sending anyway, so whether it's paused doesn't matter
        if not self.is_enabled:
            return H("", _("Disabled"), _("Won't send or receive messages until it's enabled."), H.CAUSE_DISABLED)
        if problem := self.webhook_problem:
            if problem.status == WebhookProblem.STATUS_INVALID_TOKEN:
                note = _("The provider no longer accepts its token, so it can't send or receive messages.")
                return H("bad", _("Disconnected"), note, H.CAUSE_WEBHOOK)
            if problem.host == self.callback_domain:
                note = _("The provider is sending its messages to another channel instead.")
            elif problem.host:
                note = _("The provider is sending its messages to %(host)s instead.") % {"host": problem.host}
            else:
                note = _("The provider is no longer sending its messages here.")
            return H("bad", _("Not receiving"), note, H.CAUSE_WEBHOOK)
        if is_send_paused():
            return H("bad", _("Paused"), _("The provider isn't accepting messages."), H.CAUSE_PAUSED)
        if self.is_sync_delayed():
            return H("warn", _("Not syncing"), _("The phone hasn't synced for over an hour."), H.CAUSE_SYNC)
        if self.ROLE_SEND in self.role and (failures := get_recent_failures()):
            failed, sent, since = failures.failed, failures.sent, failures.since
            if failed / sent >= self.FAILURE_RATE_DEGRADED:
                unhealthy = failed / sent >= self.FAILURE_RATE_UNHEALTHY
                # when they were sent, as a channel that's sent nothing since is judged by sends however old
                note = _("%(percent)d%% of the %(count)s messages sent since %(date)s have failed.") % {
                    "percent": round(failed / sent * 100),
                    "count": intcomma(sent),
                    "date": date_format(since, "MONTH_DAY_FORMAT"),
                }
                # unless what it's sent today is going through, when it's on the mend but still worth a look
                if (
                    failures.sent_today >= self.RECOVERING_MIN_SENT
                    and failures.failed_today / failures.sent_today < self.FAILURE_RATE_DEGRADED
                ):
                    # saying how today's went, as some can still fail, in whole percents of at least one so a few
                    # failures don't read as none, and rounded down so it's always below the rate it recovered from
                    args = {
                        "today_count": intcomma(failures.sent_today),
                        "today_percent": max(1, failures.failed_today * 100 // failures.sent_today),
                        "percent": round(failed / sent * 100),
                        "count": intcomma(sent),
                        "date": date_format(since, "MONTH_DAY_FORMAT"),
                    }
                    if failures.failed_today:
                        note = _(
                            "%(today_percent)d%% of the %(today_count)s messages sent today have failed, down from "
                            "%(percent)d%% of the %(count)s sent since %(date)s."
                        )
                    else:
                        note = _(
                            "None of the %(today_count)s messages sent today have failed, after %(percent)d%% of the "
                            "%(count)s sent since %(date)s did."
                        )
                    note = note % args
                    return H("warn", _("Recovering"), note, H.CAUSE_FAILING, since)

                # either is a problem with its health, so is red - the word says how bad
                return H("bad", _("Unhealthy") if unhealthy else _("Degraded"), note, H.CAUSE_FAILING, since)
        # amber as a channel that's stopped receiving needn't be broken, only worth a look
        if self.ROLE_RECEIVE in self.role and (quiet_since := get_quiet_since()):
            args = {"date": date_format(quiet_since, "MONTH_DAY_FORMAT")}
            if (timezone.now().date() - quiet_since).days > self.QUIET_RECENT_DAYS:
                note = _("Nothing has been received since %(date)s.") % args
                return H("warn", _("Not receiving"), note, H.CAUSE_QUIET, quiet_since)

            note = _("Nothing has been received since %(date)s, after messages on most days before that.") % args
            return H("warn", _("Quiet"), note, H.CAUSE_QUIET, quiet_since)
        if self._can_wait() and not has_received():
            return H("warn", _("Waiting"), self.WAITING_NOTE, H.CAUSE_WAITING)
        return H("good", _("Ready"), _("Sending and receiving messages."), None)

    @classmethod
    def _get_send_paused(cls, channels) -> set[int]:
        """
        The ids of those of the given channels which courier has paused sending on. Pauses are short and renewed by the
        next send that fails, so one that ended in the last minute still counts.
        """
        if not channels:
            return set()

        r = get_valkey_connection()
        with r.pipeline(transaction=False) as pipe:
            for c in channels:
                pipe.hget(COURIER_QUEUE_STATE_KEY % c.uuid, COURIER_QUEUE_PAUSED_FIELD)
            values = pipe.execute()

        cutoff = (timezone.now() - timedelta(minutes=1)).timestamp()
        return {c.id for c, until in zip(channels, values) if until is not None and float(until) > cutoff}

    @classmethod
    def _get_received(cls, channels) -> set[int]:
        """
        The ids of those of the given channels which have received any messages since they were added. Daily counts are
        only kept for so long, so channels older than that are taken to have.
        """
        today = timezone.now().date()
        oldest = today - timedelta(days=cls.TALLY_RETENTION_DAYS)

        # from the day before it was added, as counts and the workspace's timezone needn't agree on what day that was
        received = {c.id for c in channels if c.created_on.date() - timedelta(days=1) < oldest}
        rest = [c for c in channels if c.id not in received]
        if not rest:
            return received

        # there can't be counts from before a channel was added, so any incoming count at all will do
        scopes = [cls.TALLY_TEXT_IN, cls.TALLY_VOICE_IN]
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT c.id FROM unnest(%s::int[]) c(id)
                 WHERE EXISTS (
                    SELECT 1 FROM {ChannelTally._meta.db_table} t
                     WHERE t.channel_id = c.id AND ({" OR ".join(["(t.scope > %s AND t.scope < %s)"] * len(scopes))})
                 )
                """,
                [[c.id for c in rest], *[b for s in scopes for b in (f"{s}@", f"{s}@~")]],
            )
            received |= {row[0] for row in cursor.fetchall()}

        # and today's may only be counted in Valkey so far
        rest = [c for c in rest if c.id not in received]
        totals = ChannelTally.get_daily_totals_by_channel(rest, scopes, today, today + timedelta(days=1))
        return received | {channel_id for (channel_id, _day, _scope), count in totals.items() if count > 0}

    @classmethod
    def _get_quiet_since(cls, channels) -> dict[int, date]:
        """
        The day each of the given channels last received anything, by channel id, for those which have gone quiet since,
        omitting the rest. The days it's judged to have been receiving on are those up to the last, rather than up to
        today, so that it stays quiet as the days without anything add up - until the counts for too many of those days
        are older than daily counts are kept for, which leaves too little to judge it by.
        """
        if not channels:
            return {}

        today = timezone.now().date()
        scopes = [cls.TALLY_TEXT_IN, cls.TALLY_VOICE_IN]
        received = defaultdict(set)  # days that anything was received on, by channel id

        def read(channels, since, until):
            for (channel_id, day, _scope), count in ChannelTally.get_daily_totals_by_channel(
                channels, scopes, since, until
            ).items():
                if count > 0:
                    received[channel_id].add(day)

        # most channels will have received something recently, so only those which haven't need reading further back,
        # and only if they're old enough for there to be anything there
        recent_since = today - timedelta(days=cls.QUIET_RECENT_DAYS + cls.QUIET_BASELINE_DAYS - 1)
        read(channels, recent_since, today + timedelta(days=1))

        recent_cutoff = today - timedelta(days=cls.QUIET_RECENT_DAYS)
        older = [
            c
            for c in channels
            if c.created_on.date() <= recent_since and max(received.get(c.id, ()), default=date.min) < recent_cutoff
        ]
        if older:
            read(older, today - timedelta(days=cls.TALLY_RETENTION_DAYS), recent_since)

        quiet = {}
        for channel_id, days in received.items():
            last = max(days)
            if (today - last).days <= cls.QUIET_DAYS:
                continue
            if sum(1 for d in days if (last - d).days < cls.QUIET_BASELINE_DAYS) >= cls.QUIET_BASELINE_MIN_DAYS:
                quiet[channel_id] = last
        return quiet

    @classmethod
    def _get_recent_failures(cls, channels) -> dict[int, "RecentFailures"]:
        """
        How many of their most recent text messages the given channels have failed to send, by channel id, omitting
        those which haven't sent, or failed, enough to judge. Today's are judged apart, as they haven't all had time to
        fail yet, so a big send queued today would hide failures. Starts with yesterday's and goes back a day at a time
        until enough were sent, so a channel stays judged by what it last sent.
        """
        if not channels:
            return {}

        today = timezone.now().date()
        scopes = [cls.TALLY_TEXT_OUT, cls.TALLY_TEXT_FAILED]
        by_day = defaultdict(lambda: defaultdict(lambda: [0, 0]))  # failed and sent by channel id and day

        def read(channels, since, until):
            for (channel_id, day, scope), count in ChannelTally.get_daily_totals_by_channel(
                channels, scopes, since, until
            ).items():
                by_day[channel_id][day][0 if scope == cls.TALLY_TEXT_FAILED else 1] += count

        # most channels will have sent enough in the last week, so only those which haven't need reading further back
        recent_since = today - timedelta(days=cls.FAILURE_RATE_RECENT_DAYS - 1)
        read(channels, recent_since, today + timedelta(days=1))
        todays = {c.id: by_day[c.id].pop(today, [0, 0]) for c in channels}

        short = [c for c in channels if sum(s for _, s in by_day[c.id].values()) < cls.FAILURE_RATE_MIN_SENT]
        if short:
            read(short, today - timedelta(days=cls.TALLY_RETENTION_DAYS), recent_since)

        failures = {}
        for c in channels:
            failed = sent = 0
            since = None
            for day in sorted(by_day[c.id], reverse=True):
                if sent >= cls.FAILURE_RATE_MIN_SENT:
                    break
                day_failed, day_sent = by_day[c.id][day]
                failed += min(day_failed, day_sent)
                sent += day_sent
                since = day

            if sent >= cls.FAILURE_RATE_MIN_SENT or (sent and failed >= cls.FAILURE_RATE_MIN_FAILED):
                failed_today, sent_today = todays[c.id]
                failures[c.id] = RecentFailures(failed, sent, since, min(failed_today, sent_today), sent_today)

        return failures

    def check_credentials(self) -> bool:
        return self.type.check_credentials(self.config)

    def soft_delete(
        self, user, *, trigger_sync: bool = True, interrupt: bool = True, raise_twilio_errors: bool = False
    ):
        """
        Soft deletes this channel. Twilio errors can be raised instead of logged so that a user removing
        the channel can be told to try again, since Twilio would otherwise keep sending to us for its number.
        """
        from temba.channels.tasks import interrupt_channel_task

        super().soft_delete(user)

        # ask the channel type to deactivate - as this usually means calling out to external APIs it can fail
        try:
            self.type.deactivate(self)
        except TwilioRestException:
            if raise_twilio_errors:
                raise
            logger.error("Unable to deactivate a Twilio channel", exc_info=True)
        except Exception as e:
            # proceed with removing this channel but log the problem
            logger.error(f"Unable to deactivate a channel: {str(e)}", exc_info=True)

        # make the channel inactive
        self.modified_by = user
        self.deleted_on = timezone.now()
        self.save(update_fields=("deleted_on", "modified_by", "modified_on"))

        if interrupt:
            # delay mailroom call for 5 seconds, so mailroom assets cache expires
            interrupt_channel_task.apply_async((self.id,), countdown=5)

        # trigger a sync so the orphaned device learns it has been deleted - this needs the device's FCM registration
        # id which older channels may not have, and is a best effort call which shouldn't block deleting the channel
        if trigger_sync and self.is_android and self.config.get(Channel.CONFIG_FCM_ID):
            try:
                mailroom.get_client().android_sync(self)
            except Exception as e:
                logger.error(f"Unable to sync a deleted android channel: {str(e)}", exc_info=True)

        # any triggers associated with our channel get archived and soft deleted
        for trigger in self.triggers.filter(deleted_on=None):
            try:
                trigger.archive(user)
            except Exception as e:
                logger.error(f"Unable to deactivate a channel trigger: {str(e)}", exc_info=True)

            trigger.soft_delete(user)

        # any open incidents are ended
        for incident in self.incidents.filter(ended_on=None):
            incident.end()

        # delete template translations for this channel
        for trans in self.template_translations.all():
            trans.delete()

    def delete(self):
        for trigger in self.triggers.all():
            trigger.delete()

        from temba.templates.models import Template

        delete_in_batches(self.incidents.all())

        # batch deletion skips TemplateTranslation.delete, so templates based on our translations must be cleared
        # first and rebased on what's left afterwards
        based_templates = Template.objects.filter(base_translation__channel=self)
        based_template_ids = list(based_templates.values_list("id", flat=True))
        based_templates.update(base_translation=None, modified_on=timezone.now())

        delete_in_batches(self.template_translations.all())

        for template in Template.objects.filter(id__in=based_template_ids):
            template.update_base()

        delete_in_batches(self.tallies.all(), pk="pk")

        super().delete()

    def get_daily_counts(self, since: date, until: date, scopes=TALLY_MSG_SCOPES) -> dict[tuple[date, str], int]:
        """
        Gets counts by day and scope, e.g. text:in, over days from since up to until, of messages unless other scopes
        are given.
        """
        totals = ChannelTally.get_daily_totals_by_channel([self], list(scopes), since, until)
        return {(day, scope): count for (_, day, scope), count in totals.items()}

    @classmethod
    def shows_speed(cls, org) -> bool:
        """
        Whether slow channels are pointed out to the given workspace, which only happens when it's big enough for them
        to hold up its broadcasts
        """
        return org.get_contact_count() > cls.SPEED_MIN_CONTACTS

    def get_daily_failures(self, num_days: int) -> dict:
        """
        Text messages sent each day over the last num_days including today, and how many of them failed, oldest first,
        as lists of days, sent counts and failed counts. A day's failures are capped at what it sent, as a message
        failed again after a resend is tallied again.
        """
        today = timezone.now().date()
        since = today - timedelta(days=num_days - 1)
        counts = self.get_daily_counts(since, today + timedelta(days=1), (self.TALLY_TEXT_OUT, self.TALLY_TEXT_FAILED))

        days = [since + timedelta(days=d) for d in range(num_days)]
        sent = [counts.get((d, self.TALLY_TEXT_OUT), 0) for d in days]
        failed = [min(counts.get((d, self.TALLY_TEXT_FAILED), 0), s) for d, s in zip(days, sent)]
        return {"days": days, "sent": sent, "failed": failed}

    def get_speed(self) -> str | None:
        """
        Gets whether this channel is slow ("slow") or very slow ("very_slow") to send, judging by its messages per
        second limit, or None if it isn't slow
        """
        if not self.is_enabled:
            return None
        if self.tps <= self.VERY_SLOW_TPS:
            return "very_slow"
        if self.tps < self.SLOW_TPS:
            return "slow"
        return None

    @classmethod
    def prefetch_activity_series(cls, channels, *, using: str = "default"):
        """
        Prefetches the daily counts required by get_activity_series, in one read for channels of the same workspace
        """

        channels = list(channels)
        if not channels:
            return

        since, until = cls._get_activity_period()
        totals = ChannelTally.get_daily_totals_by_channel(
            channels, cls._get_activity_scopes(), since, until, using=using
        )

        by_channel = defaultdict(dict)
        for (channel_id, day, scope), count in totals.items():
            by_channel[channel_id][(day, scope)] = count

        for channel in channels:
            channel._activity_counts = by_channel.get(channel.id, {})

    @classmethod
    def _get_activity_scopes(cls) -> list[str]:
        # the failures are for the share of text messages that failed, shown instead for a channel failing
        return [*cls.TALLY_MSG_SCOPES, cls.TALLY_TEXT_FAILED]

    @classmethod
    def _get_activity_period(cls) -> tuple[date, date]:
        today = timezone.now().date()
        return today - timedelta(days=cls.ACTIVITY_SERIES_DAYS - 1), today + timedelta(days=1)

    def get_daily_series(self, num_days: int) -> dict:
        """
        Messages (text and voice) received and sent each day over the last num_days including today, oldest first, as
        lists of days, received counts and sent counts
        """
        today = timezone.now().date()
        since = today - timedelta(days=num_days - 1)
        counts = self.get_daily_counts(since, today + timedelta(days=1))

        received, sent = defaultdict(int), defaultdict(int)
        for (day, scope), count in counts.items():
            (received if scope.endswith(":in") else sent)[day] += count

        days = [since + timedelta(days=d) for d in range(num_days)]
        return {"days": days, "in": [received[d] for d in days], "out": [sent[d] for d in days]}

    @staticmethod
    def get_activity_chart_json(series: dict) -> str:
        """
        A daily series as the data of a temba-activity-chart
        """
        return json.dumps(
            {
                "days": [d.isoformat() for d in series["days"]],
                "series": [
                    {"label": str(_("Outgoing")), "values": series["out"]},
                    {"label": str(_("Incoming")), "values": series["in"]},
                ],
            }
        )

    def get_activity_series(self) -> dict:
        """
        Daily counts of incoming and outgoing messages (text and voice) for the last ACTIVITY_SERIES_DAYS days (oldest
        first), and the percentage of the text messages sent each day which failed - drives the list view sparkline.
        """

        since, until = self._get_activity_period()
        if hasattr(self, "_activity_counts"):
            counts = self._activity_counts
        else:
            totals = ChannelTally.get_daily_totals_by_channel([self], self._get_activity_scopes(), since, until)
            counts = {(day, scope): count for (_channel_id, day, scope), count in totals.items()}

        days = [since + timedelta(days=d) for d in range(self.ACTIVITY_SERIES_DAYS)]

        def series(direction: str) -> list[int]:
            scopes = [s for s in self.TALLY_MSG_SCOPES if s.endswith(f":{direction}")]
            return [sum(counts.get((day, s), 0) for s in scopes) for day in days]

        sent = [counts.get((d, self.TALLY_TEXT_OUT), 0) for d in days]
        failed = [counts.get((d, self.TALLY_TEXT_FAILED), 0) for d in days]

        return {"in": series("in"), "out": series("out"), "failed": self.get_failure_rates(sent, failed)}

    @staticmethod
    def get_failure_rates(sent: list[int], failed: list[int]) -> list[float]:
        """
        The percentage of each day's sends which failed, for a sparkline. A day which sent nothing has no rate, so takes
        the one before it rather than reading as a recovery, and days before the first send take that day's.
        """
        series, rate = [], None
        for s, f in zip(sent, failed):
            if s:
                rate = round(min(f / s, 1) * 100, 1)
            series.append(rate)

        first = next((r for r in series if r is not None), 0)
        return [first if r is None else r for r in series]

    def as_json(self, context=None) -> dict:
        """
        Internal API shape, consumed by the temba-channel-list component. The activity series and its totals come
        from the daily counts, and the health from its inputs, which the list endpoint bulk-loads for a page via
        prefetch_activity_series and prefetch_health.
        """

        activity = self.get_activity_series()

        return {
            "uuid": str(self.uuid),
            "name": self.name,
            "type": self.channel_type,
            "address": self.get_address_display(),
            "is_enabled": self.is_enabled,
            "speed": self.get_speed() if (context or {}).get("show_speed") else None,
            "health": self.health.as_json(),
            "received": sum(activity["in"]),
            "sent": sum(activity["out"]),
            "activity": activity,
            "created_on": self.created_on.isoformat(),
        }

    class Meta:
        ordering = ("-last_seen", "-pk")

        indexes = [
            models.Index(
                name="channels_android_by_last_seen",
                fields=("last_seen",),
                condition=Q(channel_type="A", deleted_on=None, last_seen__isnull=False),
            ),
        ]
        constraints = [models.CheckConstraint(condition=Q(tps__gt=0), name="channel_tps_positive")]


class RecentFailures(NamedTuple):
    """
    How many of a channel's most recent text messages before today it failed to send, and the day the earliest of them
    was sent, and how many of today's
    """

    failed: int
    sent: int
    since: date
    failed_today: int
    sent_today: int


@dataclass(frozen=True)
class ChannelHealth:
    """
    Whether a channel is working, as a value and note in a tone, and the cause when it isn't
    """

    CAUSE_DISABLED = "disabled"
    CAUSE_WEBHOOK = "webhook"
    CAUSE_PAUSED = "paused"
    CAUSE_SYNC = "sync"
    CAUSE_FAILING = "failing"
    CAUSE_QUIET = "quiet"
    CAUSE_WAITING = "waiting"

    tone: str  # good, warn or bad, or empty when the channel is off
    value: str
    note: str
    cause: str | None
    # when failing, the day the earliest of the sends it's judged by was sent, and when quiet, the day it last received
    since: date | None = None

    def as_json(self) -> dict:
        return {"tone": self.tone, "value": str(self.value), "note": str(self.note), "cause": self.cause}


class ChannelTally(BaseTally):
    """
    Channel-level totals of things which only go up, e.g. daily message counts.
    """

    owner_field = "channel"
    field_prefixes = ("C",)

    pk = models.CompositePrimaryKey("channel", "scope")
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, related_name="tallies", db_index=False)  # leads key

    @classmethod
    def get_daily_totals_by_channel(
        cls, channels, scopes: list[str], since: date, until: date, *, using: str = "default"
    ) -> dict[tuple[int, date, str], int]:
        """
        Gets totals by channel id, day and scope for the given undated scopes of each of the given channels over days
        from since up to until, omitting those with no total. See BaseTally._get_daily_totals for using.
        """
        return cls._get_daily_totals([c.id for c in channels], scopes, since, until, using=using)

    class Meta:
        indexes = [
            # for trimming
            models.Index(name="channeltally_expires_on", fields=("expires_on",), condition=Q(expires_on__isnull=False))
        ]


class ChannelEvent(UUIDMixin, models.Model):
    """
    An event other than a message that occurs between a channel and a contact. Can be used to trigger flows etc.
    """

    TYPE_CALL_OUT = "mt_call"
    TYPE_CALL_OUT_MISSED = "mt_miss"
    TYPE_CALL_IN = "mo_call"
    TYPE_CALL_IN_MISSED = "mo_miss"
    TYPE_NEW_CONVERSATION = "new_conversation"
    TYPE_REFERRAL = "referral"
    TYPE_STOP_CONTACT = "stop_contact"
    TYPE_WELCOME_MESSAGE = "welcome_message"
    TYPE_OPTIN = "optin"
    TYPE_OPTOUT = "optout"
    TYPE_DELETE_CONTACT = "delete_contact"

    # single char flag, human readable name, API readable name
    TYPE_CONFIG = (
        (TYPE_CALL_OUT, _("Outgoing Call"), "call-out"),
        (TYPE_CALL_OUT_MISSED, _("Missed Outgoing Call"), "call-out-missed"),
        (TYPE_CALL_IN, _("Incoming Call"), "call-in"),
        (TYPE_CALL_IN_MISSED, _("Missed Incoming Call"), "call-in-missed"),
        (TYPE_STOP_CONTACT, _("Stop Contact"), "stop-contact"),
        (TYPE_NEW_CONVERSATION, _("New Conversation"), "new-conversation"),
        (TYPE_REFERRAL, _("Referral"), "referral"),
        (TYPE_WELCOME_MESSAGE, _("Welcome Message"), "welcome-message"),
        (TYPE_OPTIN, _("Opt In"), "optin"),
        (TYPE_OPTOUT, _("Opt Out"), "optout"),
        (TYPE_DELETE_CONTACT, _("Delete Contact"), "delete-contact"),
    )
    TYPE_CHOICES = [(t[0], t[1]) for t in TYPE_CONFIG]

    STATUS_PENDING = "P"
    STATUS_HANDLED = "H"
    STATUS_CHOICES = ((STATUS_PENDING, "Pending"), (STATUS_HANDLED, "Handled"))

    org = models.ForeignKey(Org, on_delete=models.PROTECT)
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT)
    event_type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    status = models.CharField(max_length=1, choices=STATUS_CHOICES, null=True)
    contact = models.ForeignKey("contacts.Contact", on_delete=models.PROTECT, related_name="channel_events")
    contact_urn = models.ForeignKey(
        "contacts.ContactURN", on_delete=models.PROTECT, null=True, related_name="channel_events"
    )
    extra = JSONAsTextField(null=True, default=dict)
    occurred_on = models.DateTimeField()
    created_on = models.DateTimeField(default=timezone.now)

    log_uuids = ArrayField(models.UUIDField(), null=True)


@dataclass
class ChannelLog:
    """
    A log of an interaction with a channel
    """

    DYNAMO_TABLE = "Main"  # unprefixed table name
    REDACT_MASK = "*" * 8  # used to mask redacted values

    LOG_TYPE_UNKNOWN = "unknown"
    LOG_TYPE_MSG_SEND = "msg_send"
    LOG_TYPE_MSG_STATUS = "msg_status"
    LOG_TYPE_RECEIVE = "receive"

    # deprecated receive types, replaced by LOG_TYPE_RECEIVE, but kept for logs already in storage
    LOG_TYPE_MSG_RECEIVE = "msg_receive"
    LOG_TYPE_EVENT_RECEIVE = "event_receive"
    LOG_TYPE_MULTI_RECEIVE = "multi_receive"

    LOG_TYPE_IVR_START = "ivr_start"
    LOG_TYPE_IVR_INCOMING = "ivr_incoming"
    LOG_TYPE_IVR_CALLBACK = "ivr_callback"
    LOG_TYPE_IVR_STATUS = "ivr_status"
    LOG_TYPE_IVR_HANGUP = "ivr_hangup"
    LOG_TYPE_ATTACHMENT_FETCH = "attachment_fetch"
    LOG_TYPE_TOKEN_REFRESH = "token_refresh"
    LOG_TYPE_PAGE_SUBSCRIBE = "page_subscribe"
    LOG_TYPE_WEBHOOK_VERIFY = "webhook_verify"
    LOG_TYPE_TEMPLATE_SYNC = "template_sync"
    LOG_TYPE_WEBHOOK_CHECK = "webhook_check"
    LOG_TYPE_WEBHOOK_RECONNECT = "webhook_reconnect"
    LOG_TYPE_DISPLAY = {
        LOG_TYPE_UNKNOWN: _("Other Event"),
        LOG_TYPE_MSG_SEND: _("Message Send"),
        LOG_TYPE_MSG_STATUS: _("Message Status"),
        LOG_TYPE_RECEIVE: _("Receive"),
        LOG_TYPE_MSG_RECEIVE: _("Message Receive"),
        LOG_TYPE_EVENT_RECEIVE: _("Event Receive"),
        LOG_TYPE_MULTI_RECEIVE: _("Events Receive"),
        LOG_TYPE_IVR_START: _("IVR Start"),
        LOG_TYPE_IVR_INCOMING: _("IVR Incoming"),
        LOG_TYPE_IVR_CALLBACK: _("IVR Callback"),
        LOG_TYPE_IVR_STATUS: _("IVR Status"),
        LOG_TYPE_IVR_HANGUP: _("IVR Hangup"),
        LOG_TYPE_ATTACHMENT_FETCH: _("Attachment Fetch"),
        LOG_TYPE_TOKEN_REFRESH: _("Token Refresh"),
        LOG_TYPE_PAGE_SUBSCRIBE: _("Page Subscribe"),
        LOG_TYPE_WEBHOOK_VERIFY: _("Webhook Verify"),
        LOG_TYPE_TEMPLATE_SYNC: _("Template Sync"),
        LOG_TYPE_WEBHOOK_CHECK: _("Webhook Check"),
        LOG_TYPE_WEBHOOK_RECONNECT: _("Webhook Reconnect"),
    }

    uuid: str
    channel: Channel
    log_type: str
    http_logs: list[dict]
    errors: list[dict]
    is_error: bool
    elapsed_ms: int
    created_on: datetime

    @classmethod
    def get_retention_cutoff(cls) -> datetime:
        """
        Gets the time before which logs will have been deleted by retention. Pages pass this to components so they
        only link to logs which can still be viewed.
        """
        return timezone.now() - settings.RETENTION_PERIODS["channellog"]

    @classmethod
    def get_by_uuid(cls, channel, uuids: list) -> list:
        """
        Get logs from DynamoDB and converts them to non-persistent instances of this class
        """
        if not uuids:
            return []

        keys = [cls._get_key(channel, uuid) for uuid in uuids]
        logs = []

        for item in dynamo.batch_get(dynamo.MAIN, keys):
            if item["OrgID"] == channel.org_id:
                logs.append(cls._from_item(channel, item))

        return sorted(logs, key=lambda l: l.uuid)

    @classmethod
    def get_by_channel(cls, channel, limit=50, after_uuid=None) -> tuple[list, str, str]:
        """
        Gets latest channel logs for given channel. Returns page of logs and the resume UUID to fetch the next page.
        """

        pks = [f"cha#{channel.uuid}#{b}" for b in "0123456789abcdef"]  # each channel has 16 partitions
        after_sk = f"log#{after_uuid}" if after_uuid else None
        items, prev_after_sk, next_after_sk = dynamo.merged_page_query(
            dynamo.MAIN, pks, desc=True, limit=limit, after_sk=after_sk
        )

        prev_after_uuid = prev_after_sk.split("#")[-1] if prev_after_sk else None
        next_after_uuid = next_after_sk.split("#")[-1] if next_after_sk else None

        return [cls._from_item(channel, item) for item in items], prev_after_uuid, next_after_uuid

    @staticmethod
    def _get_key(channel, uuid: str) -> tuple[str, str]:
        return f"cha#{channel.uuid}#{str(uuid)[-1]}", f"log#{uuid}"

    @classmethod
    def _from_item(cls, channel, item: dict):
        assert item["OrgID"] == channel.org_id, "org ID mismatch for channel log"

        data = item["Data"] | dynamo.load_jsongz(item["DataGZ"])

        return cls(
            uuid=item["SK"].split("#")[1],
            channel=channel,
            log_type=data["type"],
            http_logs=data["http_logs"],
            errors=data["errors"],
            is_error=data.get("is_error", False),
            elapsed_ms=int(data["elapsed_ms"]),
            created_on=iso8601.parse_date(data["created_on"]),
        )

    def get_log_type_display(self) -> str:
        return self.LOG_TYPE_DISPLAY.get(self.log_type, self.log_type)

    def get_display(self, *, anonymize: bool, urn) -> dict:
        """
        Gets a dict representation of this log for display that is optionally anonymized
        """

        # add reference URLs to errors
        errors = [e.copy() for e in self.errors or []]
        for err in errors:
            ext_code = err.get("ext_code")
            err["ref_url"] = self.channel.type.get_error_ref_url(self.channel, ext_code) if ext_code else None

        data = {
            "uuid": str(self.uuid),
            "type": self.log_type,
            "http_logs": [h.copy() for h in self.http_logs or []],
            "errors": errors,
            "is_error": self.is_error,
            "elapsed_ms": self.elapsed_ms,
            "created_on": self.created_on.isoformat(),
        }

        if anonymize:
            self._anonymize(data, urn)

        # out of an abundance of caution, check that we're not returning one of our own credential values
        for log in data["http_logs"]:
            for secret in self.channel.type.get_redact_values(self.channel):
                assert (
                    secret not in log["url"] and secret not in log["request"] and secret not in log.get("response", "")
                )

        return data

    def _anonymize(self, data: dict, urn):
        request_keys = self.channel.type.redact_request_keys
        response_keys = self.channel.type.redact_response_keys

        for http_log in data["http_logs"]:
            http_log["url"] = self._anonymize_value(http_log["url"], urn)
            http_log["request"] = self._anonymize_value(http_log["request"], urn, redact_keys=request_keys)
            http_log["response"] = self._anonymize_value(http_log.get("response", ""), urn, redact_keys=response_keys)

        for err in data["errors"]:
            err["message"] = self._anonymize_value(err["message"], urn)

    def _anonymize_value(self, original: str, urn, redact_keys=()) -> str:
        # if log doesn't have an associated URN then we don't know what to anonymize, so redact completely
        if not original:
            return ""
        if not urn:
            return original[:10] + self.REDACT_MASK

        if redact_keys:
            redacted = redact.http_trace(original, urn.path, self.REDACT_MASK, redact_keys)
        else:
            redacted = redact.text(original, urn.path, self.REDACT_MASK)

        # if nothing was redacted, don't risk returning sensitive information we didn't find
        if original == redacted and original:
            return original[:10] + self.REDACT_MASK

        return redacted

    def __repr__(self):  # pragma: no cover
        return f"<ChannelLog: uuid={self.uuid} type={self.log_type}>"


@dataclass(frozen=True)
class AndroidSync:
    """
    The latest sync of an Android channel's phone, as mailroom records it under the android key of its sync state
    """

    synced_on: datetime
    power_source: str = ""
    power_status: str = ""
    power_level: int = 0
    network_type: str = ""
    pending_message_count: int = 0
    retry_message_count: int = 0
    incoming_command_count: int = 0
    outgoing_command_count: int = 0

    @classmethod
    def from_json(cls, data: dict):
        # anything mailroom has started recording that we don't read yet is ignored, and anything missing defaulted, so
        # one odd state can't break every page that shows channel health
        values = {f.name: data[f.name] for f in fields(cls) if f.name != "synced_on" and data.get(f.name) is not None}
        return cls(synced_on=iso8601.parse_date(data["synced_on"]), **values)


@dataclass(frozen=True)
class WebhookProblem:
    """
    A problem with a channel's connection to its provider, as mailroom records it under the webhook key of its sync
    state, where it also records when there isn't one
    """

    STATUS_REPOINTED = "repointed"  # the provider is sending its messages somewhere else, or nowhere
    STATUS_INVALID_TOKEN = "invalid_token"

    status: str
    host: str = ""  # where a repointed channel's messages are going

    @classmethod
    def from_json(cls, data: dict):
        if data.get("status") not in (cls.STATUS_REPOINTED, cls.STATUS_INVALID_TOKEN):
            return None
        return cls(status=data["status"], host=data.get("host") or "")


@dataclass(frozen=True)
class TemplatesSync:
    """
    The latest sync of a channel's templates from its provider, as mailroom records it under the templates key of its
    sync state
    """

    synced_on: datetime
    failed: bool = False

    @classmethod
    def from_json(cls, data: dict):
        return cls(synced_on=iso8601.parse_date(data["synced_on"]), failed=bool(data.get("failed")))
