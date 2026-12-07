import hashlib
import logging

from django_valkey import get_valkey_connection
from rest_framework.permissions import BasePermission

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.orgs.models import Org, OrgRole
from temba.utils import audit
from temba.utils.models import CreatedByMixin, DeletedOnMixin, JSONAsTextField, LegacyIsActiveMixin, ModifiedByMixin
from temba.utils.text import generate_secret

logger = logging.getLogger(__name__)


class BulkActionFailure:
    """
    Bulk action serializers can return a partial failure if some objects couldn't be acted on
    """

    def __init__(self, failures):
        self.failures = failures

    def as_json(self):
        return {"failures": self.failures}


class APIPermission(BasePermission):
    """
    Verifies that the user has the permission set on the endpoint view
    """

    perms_map = {
        "GET": "%(app_label)s.%(model_name)s_list",
        "POST": "%(app_label)s.%(model_name)s_create",
        "PUT": "%(app_label)s.%(model_name)s_update",
        "DELETE": "%(app_label)s.%(model_name)s_delete",
    }

    def get_required_permission(self, request, view) -> str:
        """
        Given a model and an HTTP method, return the list of permission
        codes that the user is required to have.
        """

        if hasattr(view, "permission"):
            return view.permission

        if request.method not in self.perms_map or request.method not in view.allowed_methods:
            view.http_method_not_allowed(request)

        return self.perms_map[request.method] % {
            "app_label": view.model._meta.app_label,
            "model_name": view.model._meta.model_name,
        }

    def has_permission(self, request, view):
        # viewing docs is always allowed
        if view.is_docs():
            return request.method == "GET"

        permission = self.get_required_permission(request, view)

        # no anon access to API endpoints
        if request.user.is_anonymous:
            return False

        org = request.org

        if request.auth:
            # auth token was used
            role = org.get_user_role(request.user)

            # only editors, administrators can use API tokens
            if role not in APIToken.ALLOWED_ROLES:
                return False
        elif org:
            role = org.get_user_role(request.user)
        else:
            return False

        has_perm = request.user.is_staff or role.has_api_perm(permission)
        if not has_perm:
            return False

        # servicing staff can only ever read from the API - which for most endpoints means GET
        # only, but endpoints whose POSTs don't write can declare that
        if request.user.is_staff and not role:
            return request.method == "GET" or not getattr(view, "readonly_servicing", True)

        return True


class SSLPermission(BasePermission):  # pragma: no cover
    """
    Verifies that the request used SSL if that is required
    """

    def has_permission(self, request, view):
        if getattr(settings, "SESSION_COOKIE_SECURE", False):
            return request.is_secure()
        else:
            return True


class Resthook(CreatedByMixin, ModifiedByMixin, DeletedOnMixin):
    """
    Represents a hook that a user creates on an organization. Outside apps can integrate by subscribing
    to this particular resthook.
    """

    org = models.ForeignKey(
        Org,
        on_delete=models.PROTECT,
        related_name="resthooks",
        help_text=_("The organization this resthook belongs to"),
    )

    slug = models.SlugField(help_text=_("A simple label for this event"))

    @classmethod
    def get_or_create(cls, org, slug, user):
        """
        Looks up (or creates) the resthook for the passed in org and slug
        """
        slug = slug.lower().strip()
        resthook = Resthook.objects.filter(deleted_on=None, org=org, slug=slug).first()
        if not resthook:
            resthook = Resthook.objects.create(org=org, slug=slug, created_by=user, modified_by=user)

        return resthook

    def add_subscriber(self, url, user):
        subscriber = self.subscribers.create(target_url=url, created_by=user, modified_by=user)
        self.modified_by = user
        self.save(update_fields=["modified_on", "modified_by"])
        return subscriber

    def soft_delete(self, user):
        # soft delete any active subscribers
        for s in self.subscribers.filter(is_active=True):
            s.soft_delete(user)

        # then ourselves
        self.deleted_on = timezone.now()
        self.modified_by = user
        self.save(update_fields=["deleted_on", "modified_on", "modified_by"])

    def delete(self):
        self.subscribers.all().delete()

        super().delete()

    def __str__(self):  # pragma: needs cover
        return str(self.slug)


class ResthookSubscriber(CreatedByMixin, ModifiedByMixin, LegacyIsActiveMixin):
    """
    Represents a subscriber on a specific resthook within one of our flows.
    """

    resthook = models.ForeignKey(
        Resthook, on_delete=models.PROTECT, related_name="subscribers", help_text=_("The resthook being subscribed to")
    )

    target_url = models.URLField(help_text=_("The URL that we will call when our ruleset is reached"))
    deleted_on = models.DateTimeField(null=True)

    def as_json(self):  # pragma: needs cover
        return dict(id=self.id, resthook=self.resthook.slug, target_url=self.target_url, created_on=self.created_on)

    def soft_delete(self, user):
        self.is_active = False
        self.deleted_on = timezone.now()
        self.modified_by = user
        self.save(update_fields=["is_active", "deleted_on", "modified_on", "modified_by"])

        # update our parent as well
        self.resthook.modified_by = user
        self.resthook.save(update_fields=["modified_on", "modified_by"])


class WebHookEvent(models.Model):
    """
    Represents a payload to be sent to a resthook
    """

    # the organization this event is tied to
    org = models.ForeignKey(Org, on_delete=models.PROTECT)

    # the resthook this event is for
    resthook = models.ForeignKey(Resthook, on_delete=models.PROTECT)

    # the data that would have been POSTed to this event
    data = JSONAsTextField(default=dict)

    # the method for our request
    action = models.CharField(max_length=8, default="POST")

    # when this event was created
    created_on = models.DateTimeField(default=timezone.now)


class APIToken(DeletedOnMixin):
    """
    An org+user specific access token for the API
    """

    ALLOWED_ROLES = (OrgRole.ADMINISTRATOR, OrgRole.EDITOR)

    key = models.CharField(max_length=40, primary_key=True)
    org = models.ForeignKey(Org, on_delete=models.PROTECT, related_name="api_tokens")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="api_tokens")
    created = models.DateTimeField(default=timezone.now)
    last_used_on = models.DateTimeField(null=True)

    @classmethod
    def create(cls, org, user):
        """
        Creates a new API token for this user
        """

        assert org.get_user_role(user) in cls.ALLOWED_ROLES

        token = cls.objects.create(user=user, org=org, key=generate_secret(40))

        audit.record("api_token.created", user=user, org=org, token=token.key[:4])
        return token

    def record_used(self):
        r = get_valkey_connection()
        r.sadd("api_tokens_used", self.key)

    @classmethod
    def get_used_keys(self) -> list:
        r = get_valkey_connection()
        return [k.decode() for k in r.spop("api_tokens_used", r.scard("api_tokens_used"))]

    def revoke(self, user=None):
        self.deleted_on = timezone.now()
        self.save(update_fields=("deleted_on",))

        audit.record("api_token.revoked", user=self.user, org=self.org, actor=user, token=self.key[:4])

    @property
    def digest(self) -> str:
        """
        A non-secret identifier for this token, so it can be referred to in URLs without exposing the key
        """
        return hashlib.sha256(self.key.encode()).hexdigest()[:16]

    @property
    def prefix(self) -> str:
        """
        The start of the key, enough for a user to recognize the token without it being usable
        """
        return self.key[:6]

    def as_json(self, context=None) -> dict:
        """
        Internal API shape, consumed by the temba-apitoken-list component. The full key is only ever shown once,
        when the token is created, so it's not included here.
        """
        return {
            "id": self.digest,
            "prefix": self.prefix,
            "created_on": self.created.isoformat(),
            "last_used_on": self.last_used_on.isoformat() if self.last_used_on else None,
        }

    def __str__(self):
        return self.key
