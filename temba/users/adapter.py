import logging
from urllib.parse import urlencode

from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.models import EmailAddress
from allauth.account.signals import email_changed, password_changed, password_reset, password_set
from allauth.core import context as allauth_context
from allauth.mfa.adapter import DefaultMFAAdapter
from allauth.mfa.signals import authentication_failed, authenticator_added, authenticator_removed, authenticator_reset
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.providers.base import AuthProcess
from allauth.socialaccount.signals import social_account_added

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.dispatch import receiver
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from temba.orgs.models import Invitation
from temba.users.models import User
from temba.utils import audit
from temba.utils.email.send import EmailSender

logger = logging.getLogger(__name__)


class InviteAdapterMixin:
    def post_login(self, request, user, *, email_verification, signal_kwargs, email, signup, redirect_url):
        # deferred so this module stays importable from allauth's startup
        # `adapter_check`. Importing anything from `temba.orgs.views.*` at module
        # scope runs `temba/orgs/views/__init__.py`, which star-imports the
        # heavy `views.py`; under Python 3.14's stricter `_ModuleLock` deadlock
        # detection that races with runserver's autoreloader and aborts startup.
        from temba.orgs.views.utils import switch_to_org

        # if we are working with an invite, mark it as accepted
        secret = request.session.pop("invite_secret", None)
        if secret:
            invite = Invitation.objects.filter(secret=secret, is_active=True).first()
            if invite:
                # this can happen if a SSO with a different email address is used
                if user.email != User.objects.normalize_email(invite.email):  # pragma: no cover
                    messages.add_message(
                        self.request,
                        messages.WARNING,
                        _("To accept this invitation, please login with %(email)s.") % {"email": invite.email},
                    )
                else:
                    invite.accept(user)
                    switch_to_org(request, user)

        return super().post_login(
            request,
            user,
            email_verification=email_verification,
            signal_kwargs=signal_kwargs,
            email=email,
            signup=signup,
            redirect_url=redirect_url,
        )

    def get_invite_secret(self, request):
        # the query string takes precedence over the invite stored in the session by an earlier GET
        return request.GET.get("invite", request.session.get("invite_secret", None))

    def get_invite(self, request):
        secret = self.get_invite_secret(request)

        return Invitation.objects.filter(secret=secret, is_active=True).first() if secret else None

    def is_open_for_signup(self, request, sociallogin=None):
        # only users with a valid invite can create accounts, and with SSO only for the email the invite was sent to
        invite = self.get_invite(request)
        if invite and sociallogin:
            invite_email = User.objects.normalize_email(invite.email)

            # and not if that email already belongs to someone, as the new user couldn't then be given it
            if User.get_by_email(invite_email) or EmailAddress.objects.filter(email__iexact=invite_email).exists():
                return False

            return any(User.objects.normalize_email(a.email) == invite_email for a in sociallogin.email_addresses)

        return bool(invite)


class TembaAccountAdapter(InviteAdapterMixin, DefaultAccountAdapter):
    def get_sso_only_message(self, email: str):
        """
        Returns the error for an email address whose domain requires SSO, or None.
        """
        domain = email.rsplit("@", 1)[-1].lower() if email else ""
        return {d.lower(): m for d, m in settings.SSO_ONLY_DOMAINS.items()}.get(domain)

    def pre_login(self, request, user, *, email_verification, signal_kwargs, email, signup, redirect_url):
        # users whose email domain requires SSO can't login any other way
        is_sso = bool(signal_kwargs and signal_kwargs.get("sociallogin"))
        sso_only_message = self.get_sso_only_message(user.email)
        if not is_sso and sso_only_message:
            messages.error(request, sso_only_message)
            login_url = reverse("account_login")
            if redirect_url:
                login_url += "?" + urlencode({"next": redirect_url})
            return redirect(login_url)

        return super().pre_login(
            request,
            user,
            email_verification=email_verification,
            signal_kwargs=signal_kwargs,
            email=email,
            signup=signup,
            redirect_url=redirect_url,
        )

    def send_mail(self, template_prefix, email, context):
        # our emails need some additional context
        context["branding"] = self.request.branding
        context["now"] = timezone.now()

        sender = EmailSender.from_email_type(self.request.branding, "notifications")
        sender.send([email], template_prefix, context)


class TembaSocialAccountAdapter(InviteAdapterMixin, DefaultSocialAccountAdapter):
    @staticmethod
    def _get_email(sociallogin) -> str | None:
        # OpenID Connect keeps userinfo and id_token claims apart, and providers like Azure AD only include upn and
        # preferred_username in the id_token, so check both
        extra = sociallogin.account.extra_data or {}
        claims = [c for c in (extra.get("userinfo"), extra.get("id_token")) if isinstance(c, dict)] or [extra]

        # azure ad may only provide the email as upn or preferred_username
        for key in ("email", "upn", "preferred_username"):
            for c in claims:
                if c.get(key):
                    return c[key]
        return None

    def populate_user(self, request, sociallogin, data):
        user = super().populate_user(request, sociallogin, data)
        email = self._get_email(sociallogin)
        if not user.email:
            user.email = email
        if "email" not in data and email:
            data["email"] = email
        return user

    def save_user(self, request, sociallogin, form=None):
        user = super().save_user(request, sociallogin, form)

        # signup requires an invite to one of the emails, so it's verified even if the provider didn't say so, and it
        # becomes the user's email even if the provider's primary is another, so that the invite can be accepted
        invite = self.get_invite(request)
        if invite:
            address = user.emailaddress_set.get(email=User.objects.normalize_email(invite.email))
            address.verified = True
            address.set_as_primary()

        return user

    def authenticate_by_email(self, sociallogin):
        # we connect by email ourselves in pre_social_login instead, including wiping passwords like allauth does, as
        # allauth assumes its email addresses are stored lowercase, which older ones may not be, and would then wipe
        # the passwords of users whose addresses are verified
        return None

    def pre_social_login(self, request, sociallogin):
        # providers that don't report email addresses (e.g. Azure AD may only give a upn) may still give us one in
        # other fields, but it's only verified if the provider is configured as verifying emails (VERIFIED_EMAIL)
        if not sociallogin.email_addresses:
            email = self._get_email(sociallogin)
            if email:
                verified = self.is_email_verified(sociallogin.provider, email)
                sociallogin.email_addresses = [EmailAddress(email=email, verified=verified, primary=True)]

        # connect to an existing user with a matching email, but only if that email is verified and the provider is
        # trusted for email authentication (EMAIL_AUTHENTICATION), as otherwise anyone could take over an account by
        # putting its email on their provider account. Not when the logged in user is connecting an account to
        # themselves, as that might be another user's email.
        if sociallogin.is_existing or sociallogin.state.get("process") == AuthProcess.CONNECT:
            return

        for address in sociallogin.email_addresses:
            if address.verified and self.can_authenticate_by_email(sociallogin, address.email):
                user = User.get_by_email(address.email)
                if user:
                    # if the user never verified their email, it may have been signed up by someone else who could
                    # still login with its password, so remove that
                    if not user.emailaddress_set.filter(email__iexact=address.email, verified=True).exists():
                        user.set_unusable_password()
                        user.save(update_fields=("password",))

                    sociallogin.connect(request, user)
                    return


@receiver([user_logged_in, password_changed, password_set])
def end_other_sessions(sender, request, user, **kwargs):
    # users can't have concurrent sessions, so logging in ends any previous session. Changing or setting a password
    # also cycles the session key without a new login.
    if user.session_key and user.session_key != request.session.session_key:
        request.session.delete(user.session_key)

    user.session_key = request.session.session_key
    user.save(update_fields=("session_key",))


@receiver(user_logged_in)
def audit_login(sender, request, user, **kwargs):
    audit.record("user.login", user=user, request=request)


@receiver(user_logged_out)
def audit_logout(sender, request, user, **kwargs):
    if user:
        audit.record("user.logout", user=user, request=request)


@receiver(user_login_failed)
def audit_login_failed(sender, credentials, request=None, **kwargs):
    # credentials arrive with any secrets already masked, so only the identifier tried is recorded - and only if it's
    # an email address, since people sometimes type their password into that field
    identifier = credentials.get("email") or credentials.get("username") or ""
    try:
        validate_email(identifier)
    except ValidationError:
        identifier = None

    audit.record("user.login_failed", request=request, email=identifier)


@receiver(authentication_failed)
def audit_mfa_failed(sender, request, user, authenticator, **kwargs):
    audit.record("user.mfa_failed", user=user, request=request, type=authenticator.type)


@receiver([authenticator_added, authenticator_removed, authenticator_reset])
def audit_mfa_change(sender, request, user, authenticator, signal, **kwargs):
    event = {authenticator_added: "added", authenticator_removed: "removed", authenticator_reset: "reset"}[signal]
    audit.record(f"user.mfa_{event}", user=user, request=request, type=authenticator.type)


@receiver([password_changed, password_set, password_reset])
def audit_password_change(sender, request, user, signal, **kwargs):
    event = {password_changed: "changed", password_set: "set", password_reset: "reset"}[signal]
    audit.record(f"user.password_{event}", user=user, request=request)


@receiver(email_changed)
def audit_email_change(sender, request, user, from_email_address, to_email_address, **kwargs):
    audit.record(
        "user.email_changed",
        user=user,
        request=request,
        old=from_email_address.email if from_email_address else None,
        new=to_email_address.email,
    )


@receiver(social_account_added)
def update_user_profile_picture(request, sociallogin, **kwargs):
    # not every provider has a picture for the account, and failing to fetch one shouldn't fail the login
    url = sociallogin.account.get_avatar_url()
    if not url:
        return

    # in a savepoint so that a failure to save it doesn't break the transaction the login is in
    try:
        with transaction.atomic():
            sociallogin.user.fetch_avatar(url)
    except Exception:
        logger.warning("unable to fetch avatar for social account", exc_info=True)


class TembaMFAAdapter(DefaultMFAAdapter):
    def _get_site_name(self) -> str:
        return allauth_context.request.get_host()

    def build_totp_url(self, user, secret: str) -> str:
        url = super().build_totp_url(user, secret)

        # some totp clients support images in the QR code
        url = f"{url}&image={self.request.branding.get('logos').get('favico')}"
        return url
