import time
from urllib.parse import urljoin

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, UserManager as AuthUserManager
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.db import models, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.utils import audit
from temba.utils.fields import UploadToIdPathAndRename
from temba.utils.http import untrusted_session
from temba.utils.models.base import LegacyIDMixin, UUIDMixin
from temba.utils.uuid import uuid4


def get_sso_only_message(email: str):
    """
    Returns the error for an email address whose domain requires SSO, or None.
    """
    domain = email.rsplit("@", 1)[-1].lower() if email else ""
    return {d.lower(): m for d, m in settings.SSO_ONLY_DOMAINS.items()}.get(domain)


class UserManager(AuthUserManager):
    @classmethod
    def normalize_email(cls, email: str) -> str:
        # treat the whole address as case insensitive, not just the domain part, so it can be matched exactly
        return super().normalize_email(email).lower()

    def get_by_natural_key(self, email: str):
        return self.get(email=self.normalize_email(email))

    def create_user(self, email: str, password: str, **extra_fields):
        """
        Create and save a user with the given email and password.
        """
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save()
        return user

    def create_system_user(self):
        """
        Creates the system user
        """
        user = self.model(email=User.SYSTEM["email"], first_name=User.SYSTEM["first_name"], is_system=True)
        user.save()
        return user

    def create_agent_user(self, name: str):
        """
        Creates the user for an AI agent. It has no real email address or usable password, so it can't log in.
        """
        user = self.model(email=f"agent-{uuid4()}", first_name=name, is_agent=True)
        user.set_unusable_password()
        user.save()
        return user


class User(LegacyIDMixin, UUIDMixin, AbstractBaseUser, PermissionsMixin):
    SYSTEM = {"email": "system", "first_name": "System"}

    # Django auth and allauth save users whole, e.g. on setting a password, and only this app writes them
    allow_unscoped_save = True

    EMAIL_FIELD = "email"
    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    AVATAR_MAX_SIZE = 2 * 1024 * 1024  # bytes
    AVATAR_FETCH_TIMEOUT = 10  # seconds
    AVATAR_MAX_REDIRECTS = 3

    first_name = models.CharField(_("first name"), max_length=150, blank=True)
    last_name = models.CharField(_("last name"), max_length=150, blank=True)
    email = models.EmailField(_("email address"), unique=True)
    language = models.CharField(max_length=8, choices=settings.LANGUAGES, default=settings.DEFAULT_LANGUAGE)
    avatar = models.ImageField(upload_to=UploadToIdPathAndRename("avatars/"), storage=storages["public"], null=True)

    date_joined = models.DateTimeField(default=timezone.now)
    is_system = models.BooleanField(default=False)
    is_agent = models.BooleanField(default=False)  # the user of an AI agent (see temba.ai.models.Agent)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    # optional customer support fields
    external_id = models.CharField(max_length=128, null=True)
    verification_token = models.CharField(max_length=64, null=True)

    # generic bucket of UI state, e.g. card order on the contact read page
    settings = models.JSONField(default=dict)

    # the user's only session, as logging in ends any other
    session_key = models.CharField(max_length=40, null=True)

    objects = UserManager()

    def clean(self):
        super().clean()

        self.email = self.__class__.objects.normalize_email(self.email)

    def save(self, *args, **kwargs):
        self.email = self.__class__.objects.normalize_email(self.email)

        super().save(*args, **kwargs)

    @classmethod
    def create(cls, email: str, first_name: str, last_name: str, password: str, language: str = None):
        assert not cls.get_by_email(email), "user with this email already exists"

        return cls.objects.create_user(
            email=email,
            first_name=first_name,
            last_name=last_name,
            password=password,
            language=language or settings.DEFAULT_LANGUAGE,
        )

    @classmethod
    def get_or_create(cls, email: str, first_name: str, last_name: str, password: str, language: str = None):
        obj = cls.get_by_email(email)
        if obj:
            obj.first_name = first_name
            obj.last_name = last_name
            obj.save(update_fields=("first_name", "last_name"))
            return obj

        return cls.create(email, first_name, last_name, password=password, language=language)

    @classmethod
    def get_by_email(cls, email: str):
        return cls.objects.filter(email=cls.objects.normalize_email(email)).first()

    @classmethod
    def get_system_user(cls):
        """
        Gets the system user
        """
        return cls.objects.get(email=cls.SYSTEM["email"])

    @property
    def name(self) -> str:
        return self.get_full_name()

    def get_full_name(self):
        """
        Return the first_name plus the last_name, with a space in between.
        """
        full_name = "%s %s" % (self.first_name, self.last_name)
        return full_name.strip()

    def get_orgs(self, request=None):
        """
        Gets the orgs that this user has access to, either as a member or via one of the org's admin groups. The request
        is optional and allows the listing to be narrowed for the context of a request, e.g. by brand.
        """
        from temba.orgs.models import Org, OrgMembership

        is_member = Exists(OrgMembership.objects.filter(org=OuterRef("id"), user=self))
        is_group_admin = Exists(self.groups.filter(admin_orgs=OuterRef("id")))

        return Org.objects.filter(deleted_on=None).filter(is_member | is_group_admin).order_by("name")

    def get_owned_orgs(self):
        """
        Gets the orgs where this user is the only user.
        """
        owned_orgs = []
        for org in self.orgs.filter(deleted_on=None):
            if not org.users.exclude(id=self.id).exists():
                owned_orgs.append(org)
        return owned_orgs

    def is_verified(self) -> bool:
        """
        Returns whether this user has a verified email address.
        """
        return self.emailaddress_set.filter(primary=True, verified=True).exists()

    def set_verified(self, verified: bool):
        """
        Manually verify or unverify this user's email address.
        """

        self.emailaddress_set.update_or_create(
            email=self.email, defaults={"email": self.email, "primary": True, "verified": verified}
        )

    @property
    def is_sso_only(self) -> bool:
        """
        Returns whether this user's email domain is one that can only login with SSO.
        """

        return bool(get_sso_only_message(self.email))

    def is_sso_session(self, request) -> bool:
        """
        Returns whether this user can only login with SSO, and that is how they logged into the given request's
        session. Their email domain alone isn't enough, as a session can predate its domain becoming SSO only or the
        user changing to an address on it.
        """
        from allauth.account.internal.flows.login import get_authentication_records

        if not self.is_sso_only:
            return False

        return any(r.get("method") == "socialaccount" for r in get_authentication_records(request, self))

    @property
    def is_mfa_enabled(self) -> bool:
        """
        Returns whether this user has MFA enabled.
        """

        return bool(self.authenticator_set.all())

    def disable_mfa(self):
        """
        Disables this user's MFA.
        """

        self.authenticator_set.all().delete()

    def has_org_perm(self, org, permission: str) -> bool:
        """
        Determines if a user has the given permission in the given org.
        """

        # has it innately? e.g. via a permission group configured by the install
        if self.has_perm(permission):
            return True

        role = org.get_user_role(self)
        if not role:
            return False

        return role.has_perm(permission)

    def get_api_tokens(self, org):
        """
        Gets this users active API tokens for the given org
        """
        return self.api_tokens.filter(org=org, deleted_on=None)

    def as_engine_ref(self) -> dict:
        return {"uuid": str(self.uuid), "name": self.name}

    def as_chat_ref(self) -> dict:
        return {"uuid": str(self.uuid), "name": self.name, "avatar": self.avatar.url if self.avatar else None}

    def fetch_avatar(self, url: str):
        """
        Fetches the image at the given URL and stores it as this user's avatar. The URL comes from a login provider,
        which may let its users choose it, so it's only kept if it's a reasonably sized image.
        """
        deadline = time.monotonic() + self.AVATAR_FETCH_TIMEOUT

        # redirects are followed here rather than by requests, which would read each redirect's body in full
        with untrusted_session() as session:
            for _hop in range(self.AVATAR_MAX_REDIRECTS + 1):
                with session.get(
                    url, timeout=self.AVATAR_FETCH_TIMEOUT, stream=True, allow_redirects=False
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and "Location" in response.headers:
                        url = urljoin(url, response.headers["Location"])
                    else:
                        content = self._read_avatar(response, deadline)
                        break

                if time.monotonic() > deadline:
                    raise ValueError("avatar is too slow to fetch")
            else:
                raise ValueError("avatar URL redirects too many times")

        replaced = self.avatar.name if self.avatar else None

        self.avatar.save(f"{self.pk}_profile.jpg", ContentFile(content), save=False)
        self.save(update_fields=("avatar",))

        # each avatar is stored under a new name, so remove the one this replaced once that's committed
        if replaced:
            storage = self.avatar.storage
            transaction.on_commit(lambda: storage.delete(replaced))

    def _read_avatar(self, response, deadline: float) -> bytes:
        if response.status_code != 200:
            raise ValueError(f"avatar URL returned status {response.status_code}")
        if not response.headers.get("Content-Type", "").lower().startswith("image/"):
            raise ValueError("avatar URL isn't an image")

        content_length = response.headers.get("Content-Length", "")
        if content_length.isdigit() and int(content_length) > self.AVATAR_MAX_SIZE:
            raise ValueError("avatar is too big")

        # read whatever each socket read gives us, rather than waiting on chunks of a given size, so that a slow
        # response is noticed as soon as it passes the deadline
        content = b""
        while chunk := response.raw.read1(64 * 1024, decode_content=True):
            content += chunk
            if len(content) > self.AVATAR_MAX_SIZE or time.monotonic() > deadline:
                raise ValueError("avatar is too big or too slow to fetch")

        return content

    def release(self, user):
        """
        Deactivates this user, and soft deletes any orgs of which they are the sole owner.
        """
        audit.record("user.deleted", user=self, actor=user)

        self.first_name = ""
        self.last_name = ""
        self.email = f"{str(uuid4())}@temba.io"
        self.password = ""
        self.is_active = False
        self.save(update_fields=("first_name", "last_name", "email", "password", "is_active"))

        # cleanup allauth stuff
        self.socialaccount_set.all().delete()
        self.emailaddress_set.all().delete()

        # revoke any API tokens, one by one so each is recorded
        for token in self.api_tokens.filter(deleted_on=None):
            token.revoke(user)

        # remove from any permission groups
        self.groups.clear()

        # soft delete any orgs we own
        for org in self.get_owned_orgs():
            org.soft_delete(user, deactivate_users=False)

        # remove user from all roles on other orgs
        for org in self.orgs.filter(deleted_on=None):
            org.remove_user(self)

    def __str__(self):
        return self.name or self.email

    class Meta:
        verbose_name = _("user")
        verbose_name_plural = _("users")
