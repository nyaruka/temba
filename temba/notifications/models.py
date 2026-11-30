import logging
from abc import abstractmethod

from django.conf import settings
from django.core import signing
from django.db import models, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.channels.models import Channel
from temba.contacts.models import ContactImport
from temba.orgs.models import Export, Org, OrgMembership
from temba.users.models import User
from temba.utils.email import EmailSender

logger = logging.getLogger(__name__)


class IncidentType:
    slug: str
    title: str

    # whether notification emails are sent even to users who have turned them off
    email_required = False

    # whether notification emails are sent even to users whose address isn't verified - only for incidents a user must
    # hear about, since nobody has confirmed the address belongs to them or that it isn't a typo
    email_unverified = False

    @classmethod
    def end_ongoing(cls, org):
        """
        Ends any ongoing incidents of this type in the given org
        """
        for incident in org.incidents.filter(incident_type=cls.slug, ended_on=None):
            incident.end()

    def get_email_subject(self, incident) -> str:
        return _("Incident") + ": " + self.title

    def get_notification_scope(self, incident) -> str:
        return str(incident.id)

    def get_notification_target_url(self, incident) -> str:
        return reverse("notifications.incident_list")

    def as_json(self, incident) -> dict:
        return {
            "type": incident.incident_type,
            "started_on": incident.started_on.isoformat(),
            "ended_on": incident.ended_on.isoformat() if incident.ended_on else None,
        }


class IncidentQuerySet(models.QuerySet):
    def registered(self):
        """
        Excludes incidents whose type isn't registered, e.g. one a deployment no longer provides
        """
        from .incidents import TYPES  # noqa

        return self.filter(incident_type__in=TYPES.keys())


class Incident(models.Model):
    """
    Models a problem with something in a workspace - e.g. a channel experiencing high error rates, webhooks in a flow
    experiencing poor response times.
    """

    id = models.BigAutoField(primary_key=True)
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="incidents")
    incident_type = models.CharField(max_length=32)

    # The scope is what we maintain uniqueness of ongoing incidents for within an org. For incident types with an
    # associated object, this will be the UUID of the object.
    scope = models.CharField(max_length=36)

    started_on = models.DateTimeField(default=timezone.now)
    ended_on = models.DateTimeField(null=True)

    channel = models.ForeignKey(Channel, null=True, on_delete=models.PROTECT, related_name="incidents")

    objects = IncidentQuerySet.as_manager()

    @classmethod
    def get_or_create(cls, org, incident_type: str, *, scope: str, **kwargs):
        from .types.builtin import IncidentStartedNotificationType

        incident, created = cls.objects.get_or_create(
            org=org,
            incident_type=incident_type,
            scope=scope,
            ended_on=None,
            defaults=kwargs,
        )
        if created:
            IncidentStartedNotificationType.create(incident)
        return incident

    def end(self):
        """
        Ends this incident
        """
        self.ended_on = timezone.now()
        self.save(update_fields=("ended_on",))

    @property
    def template(self) -> str:
        return f"notifications/incidents/{self.incident_type.replace(':', '_')}.html"

    @property
    def email_template(self) -> str:
        return f"notifications/email/incident_started.{self.incident_type.replace(':', '_')}"

    @property
    def type(self) -> IncidentType:
        from .incidents import TYPES  # noqa

        return TYPES[self.incident_type]

    def as_json(self) -> dict:
        return self.type.as_json(self)

    class Meta:
        indexes = [
            # used to find ongoing incidents which may be ended
            models.Index(name="incidents_ongoing", fields=("incident_type",), condition=Q(ended_on=None)),
            # used to list an org's ongoing and ended incidents in the UI
            models.Index(name="incidents_org_ongoing", fields=("org", "-started_on"), condition=Q(ended_on=None)),
            models.Index(
                name="incidents_org_ended", fields=("org", "-started_on"), condition=Q(ended_on__isnull=False)
            ),
        ]
        constraints = [
            # used to check if we already have an existing ongoing incident for something
            models.UniqueConstraint(
                name="incidents_ongoing_scoped", fields=["org", "incident_type", "scope"], condition=Q(ended_on=None)
            ),
        ]


class NotificationType:
    slug = None
    email_subject = None
    email_template = None

    @abstractmethod
    def get_target_url(self, notification) -> str:  # pragma: no cover
        pass

    def get_email_subject(self, notification) -> str:  # pragma: no cover
        """
        For types that support sending as email, this is the subject of the email
        """
        return ""

    def get_email_template(self, notification) -> str:  # pragma: no cover
        """
        For types that support sending as email, this is the template to use
        """
        return ""

    def is_email_required(self, notification) -> bool:
        """
        Whether this notification is emailed even to users who have turned off notification emails
        """
        return False

    def get_email_context(self, notification, branding: dict):
        read_url = reverse("notifications.notification_read", args=[notification.id])
        return {
            "notification": notification,
            "read_url": f"https://{branding['domain']}{read_url}",
            "is_member": OrgMembership.objects.filter(org=notification.org, user=notification.user).exists(),
            "unsubscribe_url": notification.get_unsubscribe_url(),
        }

    def as_json(self, notification) -> dict:
        return {
            "type": notification.type.slug,
            "created_on": notification.created_on.isoformat(),
            "url": reverse("notifications.notification_read", args=[notification.id]),
            "is_seen": notification.is_seen,
        }


class NotificationQuerySet(models.QuerySet):
    def registered(self):
        """
        Excludes notifications whose type, or incident's type, isn't registered, e.g. one a deployment no longer provides
        """
        from .incidents import TYPES as INCIDENT_TYPES  # noqa
        from .types import TYPES  # noqa

        return self.filter(notification_type__in=TYPES.keys()).filter(
            Q(incident=None) | Q(incident__incident_type__in=INCIDENT_TYPES.keys())
        )


class Notification(models.Model):
    """
    A user specific notification
    """

    MEDIUM_UI = "U"
    MEDIUM_EMAIL = "E"

    EMAIL_STATUS_PENDING = "P"
    EMAIL_STATUS_SENT = "S"
    EMAIL_STATUS_NONE = "N"
    EMAIL_STATUS_UNVERIFIED = "U"
    EMAIL_STATUS_CHOICES = (
        (EMAIL_STATUS_PENDING, "Pending"),
        (EMAIL_STATUS_SENT, "Sent"),
        (EMAIL_STATUS_NONE, "None"),
        (EMAIL_STATUS_UNVERIFIED, "Unverified"),
    )

    id = models.BigAutoField(primary_key=True)
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="notifications")
    notification_type = models.CharField(max_length=32)
    medium = models.CharField(max_length=2)

    # The scope is what we maintain uniqueness of unseen notifications for within an org. For some notification types,
    # user can only have one unseen of that type per org, and so this will be an empty string. For other notification
    # types like channel alerts, it will be the UUID of an object.
    scope = models.CharField(max_length=36)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="notifications")
    is_seen = models.BooleanField(default=False)
    email_address = models.EmailField(null=True)  # only used when dest email != current user email
    email_status = models.CharField(choices=EMAIL_STATUS_CHOICES, max_length=1, default=EMAIL_STATUS_NONE)
    created_on = models.DateTimeField(default=timezone.now)

    export = models.ForeignKey(Export, null=True, on_delete=models.PROTECT, related_name="notifications")
    contact_import = models.ForeignKey(ContactImport, null=True, on_delete=models.PROTECT, related_name="notifications")
    incident = models.ForeignKey(Incident, null=True, on_delete=models.PROTECT, related_name="notifications")
    data = models.JSONField(null=True, default=dict)

    objects = NotificationQuerySet.as_manager()

    UNSUBSCRIBE_SALT = "notifications.unsubscribe"

    @classmethod
    def from_unsubscribe_token(cls, token: str):
        """
        Gets the membership whose notification emails the given unsubscribe token turns off, if it's valid and that
        membership still exists
        """
        try:
            org_id, user_id = signing.loads(token, salt=cls.UNSUBSCRIBE_SALT)
        except signing.BadSignature, TypeError, ValueError:
            return None

        return OrgMembership.objects.filter(org_id=org_id, org__deleted_on=None, user_id=user_id).first()

    @classmethod
    def unsubscribe(cls, membership):
        """
        Turns off notification emails for the given membership, including any already waiting to be sent
        """
        membership.email_notifications = False
        membership.save(update_fields=("email_notifications",))

        pending = cls.objects.filter(
            org_id=membership.org_id, user_id=membership.user_id, email_status=cls.EMAIL_STATUS_PENDING
        ).select_related("incident")
        cancel = [n.id for n in pending if not n.type.is_email_required(n)]
        cls.objects.filter(id__in=cancel).update(email_status=cls.EMAIL_STATUS_NONE)

    def get_unsubscribe_url(self) -> str | None:
        """
        Gets an absolute URL which lets the recipient of this notification's email turn off notification emails for
        this workspace without logging in. The token can only turn emails off, never on, so leaking it costs at most an
        unwanted unsubscribe, and it doesn't expire since old emails should keep working.
        """

        # no point offering it for emails they'd get anyway, or to users without a membership, e.g. staff
        if self.type.is_email_required(self) or not OrgMembership.objects.filter(org=self.org, user=self.user).exists():
            return None

        token = signing.dumps([self.org_id, self.user_id], salt=self.UNSUBSCRIBE_SALT)
        path = reverse("notifications.notification_unsubscribe", args=[token])
        return f"https://{self.org.branding['domain']}{path}"

    @classmethod
    def create_all(
        cls,
        org,
        notification_type: str,
        *,
        scope: str,
        users,
        medium: str = MEDIUM_UI,
        email_required: bool = False,
        email_unverified: bool = False,
        **kwargs,
    ):
        # users who've turned off emails for this workspace - users without a membership, e.g. staff, have nowhere to
        # turn them off so always get them
        opted_out = set()
        if cls.MEDIUM_EMAIL in medium and not email_required:
            opted_out = set(
                OrgMembership.objects.filter(org=org, email_notifications=False).values_list("user_id", flat=True)
            )

        created = []
        for user in users:
            # send email if notification type supports it, the user wants it, and their email is verified (or needn't be)
            email_status = cls.EMAIL_STATUS_NONE
            if cls.MEDIUM_EMAIL in medium and user.id not in opted_out:
                if email_unverified or user.is_verified():
                    email_status = cls.EMAIL_STATUS_PENDING
                else:
                    email_status = cls.EMAIL_STATUS_UNVERIFIED

            lookup = dict(
                org=org,
                notification_type=notification_type,
                scope=scope,
                user=user,
                is_seen=cls.MEDIUM_UI not in medium,
                medium=medium,
            )
            defaults = {"email_status": email_status, **kwargs}

            # an existing unseen notification is reused whatever its email status, since the user's settings may have
            # changed since and notifications_unseen_scoped allows only one, but email-only notifications are created
            # seen so they're only deduped against ones still waiting to send the same email
            if cls.MEDIUM_UI not in medium:
                lookup["email_status"] = defaults.pop("email_status")

            notification, is_new = cls.objects.get_or_create(**lookup, defaults=defaults)

            # UI notifications are delivered live over the user's realtime socket; collect the newly created ones so
            # they can be published once the surrounding transaction commits
            if is_new and cls.MEDIUM_UI in medium:
                created.append(notification)

        if created:
            transaction.on_commit(lambda: cls._publish(org, created))

    @classmethod
    def _publish(cls, org, notifications):
        """
        Best-effort realtime delivery of newly created UI notifications to their users' sockets, via mailroom - which
        owns the socket addressing, subscriber-presence check and centrifugo publish, so those have one implementation
        for both the notifications mailroom creates and the ones we create here. Users are identified by UUID because
        that's what socket addressing uses, and because the user may not belong to the workspace (e.g. staff). A
        failure must not fail the creating operation: the notifications are already persisted and will still show on
        the next page load.
        """
        from temba.mailroom import get_client

        items = [{"user_uuid": str(n.user.uuid), "data": n.as_json()} for n in notifications]
        try:
            get_client().notification_publish(org, items)
        except Exception:
            logger.exception("error publishing notifications to mailroom")

    def send_email(self):
        subject = self.type.get_email_subject(self)
        template = self.type.get_email_template(self)
        context = self.type.get_email_context(self, self.org.branding)

        if subject and template:
            # lets mail clients offer their own one-click unsubscribe (RFC 8058)
            headers = {}
            if unsubscribe_url := context.get("unsubscribe_url"):
                headers = {
                    "List-Unsubscribe": f"<{unsubscribe_url}>",
                    "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                }

            sender = EmailSender.from_email_type(self.org.branding, "notifications")
            sender.send(
                [self.email_address or self.user.email],
                template,
                context,
                f"[{self.org.name}] {subject}",
                headers=headers,
            )
        else:  # pragma: no cover
            logger.error(f"pending emails for notification type {self.type.slug} not configured for email")

        self.email_status = Notification.EMAIL_STATUS_SENT
        self.save(update_fields=("email_status",))

    def get_target_url(self) -> str:
        return self.type.get_target_url(self)

    def clear(self):
        self.is_seen = True
        self.save(update_fields=("is_seen",))

    @classmethod
    def mark_seen(cls, org, user, notification_type: str = None, *, scope: str = None):
        notifications = cls.objects.filter(org_id=org.id, user=user, is_seen=False)

        if notification_type:
            notifications = notifications.filter(notification_type=notification_type)
        if scope is not None:
            notifications = notifications.filter(scope=scope)

        notifications.update(is_seen=True)

    @classmethod
    def get_unseen_count(cls, org: Org, user: User) -> int:
        return org.counts.filter(scope=f"notifications:{user.id}:U").sum()

    @property
    def type(self):
        from .types import TYPES  # noqa

        return TYPES[self.notification_type]

    def as_json(self, context=None) -> dict:
        return self.type.as_json(self)

    class Meta:
        indexes = [
            # used to list org specific notifications for a user in the UI
            models.Index(
                name="notifications_user_ui",
                fields=["org", "user", "-created_on", "-id"],
                condition=Q(medium__contains="U"),
            ),
            # used to find notifications with pending email sends
            models.Index(name="notifications_email_pending", fields=["created_on"], condition=Q(email_status="P")),
            # used for notification types where the target URL clears all of that type (e.g. incident_started)
            models.Index(
                name="notifications_unseen_of_type",
                fields=["org", "notification_type", "user"],
                condition=Q(is_seen=False),
            ),
        ]
        constraints = [
            # used to check if we already have existing unseen notifications for something or to clear unseen
            # notifications when visiting their target URL
            models.UniqueConstraint(
                name="notifications_unseen_scoped",
                fields=["org", "notification_type", "scope", "user"],
                condition=Q(is_seen=False),
            ),
        ]
