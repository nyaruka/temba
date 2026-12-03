import socket
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import requests
from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from allauth.core import context as allauth_context
from allauth.socialaccount.adapter import get_adapter as get_social_adapter
from allauth.socialaccount.helpers import complete_social_login
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers import registry
from allauth.socialaccount.providers.openid_connect.provider import OpenIDConnectProvider

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils.functional import lazystr

from temba.orgs.models import Invitation, OrgRole
from temba.tests.base import TembaTest, cleanup
from temba.tests.requests import MockResponse
from temba.users.models import User

real_getaddrinfo = socket.getaddrinfo


class UserAuthTest(TembaTest):
    # Auth is handled by allauth, only test things we override in any way
    def test_no_workspace_alert(self):
        # users with a workspace don't see the invitation-needed alert on account pages
        self.login(self.admin)
        response = self.client.get(reverse("account_change_password"))
        self.assertNotContains(response, "need an invitation to continue")

        # but users without one do
        user = User.create(
            email="noworkspace@temba.io", first_name="Nelly", last_name="Noworkspace", password="Qwerty123"
        )
        self.login(user)
        response = self.client.get(reverse("account_change_password"))
        self.assertContains(response, "need an invitation to continue")

        # unless the brand offers self-serve signup
        with override_settings(BRAND={**settings.BRAND, "signup_url": "/org/signup/"}):
            response = self.client.get(reverse("account_change_password"))
            self.assertNotContains(response, "need an invitation to continue")

    def test_login_with_invalid_invite(self):
        response = self.client.get(f"{reverse('account_login')}?invite=invalid")
        self.assertContains(response, "Sorry, your invitation is no longer valid. Please request a new invite.")

    def test_change_password(self):
        # make sure we get the correct help text on change password page
        self.login(self.admin)

        change_password_url = reverse("account_change_password")
        response = self.client.get(change_password_url)
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "At least 8 characters or more")

    def test_concurrent_sessions(self):
        laptop, phone = Client(), Client()
        credentials = {"login": self.admin.email, "password": self.default_password}

        laptop.post(reverse("account_login"), credentials)
        self.assertEqual(200, laptop.get(reverse("account_change_password")).status_code)

        self.admin.refresh_from_db()
        self.assertEqual(laptop.session.session_key, self.admin.session_key)

        # logging in on another device ends the first session
        phone.post(reverse("account_login"), credentials)
        self.assertEqual(200, phone.get(reverse("account_change_password")).status_code)
        self.assertLoginRedirect(laptop.get(reverse("account_change_password")))

        self.admin.refresh_from_db()
        self.assertEqual(phone.session.session_key, self.admin.session_key)

        # logging in again on the same device keeps it the only session
        phone.post(reverse("account_login"), credentials)
        self.assertEqual(200, phone.get(reverse("account_change_password")).status_code)

        # changing password cycles the session key, which is still tracked
        phone.post(
            reverse("account_change_password"),
            {"oldpassword": self.default_password, "password1": "Sup3rS3cret!", "password2": "Sup3rS3cret!"},
        )
        self.assertEqual(200, phone.get(reverse("account_change_password")).status_code)

        self.admin.refresh_from_db()
        self.assertEqual(phone.session.session_key, self.admin.session_key)

        laptop.post(reverse("account_login"), {"login": self.admin.email, "password": "Sup3rS3cret!"})
        self.assertEqual(200, laptop.get(reverse("account_change_password")).status_code)
        self.assertLoginRedirect(phone.get(reverse("account_change_password")))

    def test_mfa(self):
        self.login(self.admin)
        mfa_url = reverse("mfa_activate_totp")

        # we should be forced to reauthenticate before we can get to mfa
        response = self.client.get(mfa_url)
        self.assertRedirect(response, reverse("account_reauthenticate"))

        # Reauthenticate and make sure we get the QR code
        response = self.client.post(
            f"{reverse('account_reauthenticate')}?{urlencode({'next': mfa_url})}",
            {"login": self.admin.email, "password": self.default_password},
            follow=True,
        )
        self.assertContains(response, "scan the QR code below")

    def test_add_email(self):
        # we override change email to ensure the new email is not already in use
        self.login(self.admin)
        add_email_url = reverse("account_email")

        # try to change our email address to one that is already in use
        response = self.client.post(add_email_url, {"email": self.admin2.email, "action_add": True})

        self.assertEqual(200, response.status_code)
        form = response.context.get("form")
        self.assertFormError(form, "email", "This email is already in use")

        # now try to change our email address to a new one
        response = self.client.post(add_email_url, {"email": "newemail@temba.io", "action_add": True})
        self.assertRedirect(response, reverse("account_email"))

        # we should see the new email now
        emails = self.admin.emailaddress_set.all()
        self.assertEqual(2, emails.count())
        self.assertTrue(emails.filter(email="newemail@temba.io").exists())

    @override_settings(SSO_ONLY_DOMAINS={"SSO-Corp.com": lazystr("Use <b>Sign In with SSO Corp</b> instead.")})
    def test_sso_only_domains(self):
        login_url = reverse("account_login")

        # logging in with a password from a non-matching domain works
        response = self.client.post(login_url, {"login": self.admin.email, "password": self.default_password})
        self.assertRedirect(response, reverse("orgs.org_choose"))
        self.client.logout()

        # but a user whose email domain requires SSO is sent back to the login page with the error for that domain
        user = self.create_user("uma@sso-corp.com")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.org.add_user(user, OrgRole.EDITOR)

        response = self.client.post(login_url, {"login": user.email, "password": self.default_password})
        self.assertRedirect(response, login_url)

        response = self.client.get(login_url)
        self.assertContains(response, "Use &lt;b&gt;Sign In with SSO Corp&lt;/b&gt; instead.")
        self.assertNotIn("_auth_user_id", self.client.session)

        # and keeps where they were going
        response = self.client.post(f"{login_url}?next=/msg/", {"login": user.email, "password": self.default_password})
        self.assertEqual(f"{login_url}?next=%2Fmsg%2F", response.url)
        self.assertNotIn("_auth_user_id", self.client.session)

        # whereas a social login for the same user is allowed through
        adapter = get_adapter()
        request = RequestFactory().get("/")
        response = adapter.pre_login(
            request,
            user,
            email_verification="none",
            signal_kwargs={"sociallogin": Mock()},
            email=None,
            signup=False,
            redirect_url=None,
        )
        self.assertIsNone(response)

        # and an invited user from that domain can't signup with a password
        invitation = Invitation.create(self.org, self.admin, "sid@sso-corp.com", OrgRole.EDITOR)
        response = self.client.post(
            f"{reverse('account_signup')}?invite={invitation.secret}",
            {"first_name": "Sid", "last_name": "Sso", "email": "sid@sso-corp.com", "password1": "arstqwfp"},
        )
        self.assertFormError(response.context["form"], "email", "Use <b>Sign In with SSO Corp</b> instead.")
        self.assertFalse(User.objects.filter(email="sid@sso-corp.com").exists())

    def _social_login(
        self, provider_id: str, response: dict, *, process: str = "login", user=None, invite=None, extra_emails=()
    ):
        request = RequestFactory().get("/")
        SessionMiddleware(lambda r: None).process_request(request)
        if invite:
            request.session["invite_secret"] = invite.secret
        request._messages = FallbackStorage(request)
        request.user = user or AnonymousUser()
        request.branding = settings.BRAND
        request.org = None

        with allauth_context.request_context(request):
            provider = get_social_adapter().get_provider(request, provider_id)
            sociallogin = provider.sociallogin_from_response(request, response)
            sociallogin.email_addresses += [EmailAddress(email=e, verified=True, primary=False) for e in extra_emails]
            sociallogin.state = {"process": process}
            complete_social_login(request, sociallogin)

        return request

    @patch("temba.users.models.User.fetch_avatar")
    def test_social_login(self, mock_fetch_avatar):
        def google_settings(**kwargs):
            google = {"EMAIL_AUTHENTICATION": True, "APPS": [{"client_id": "1234", "secret": "sesame"}]}
            return override_settings(SOCIALACCOUNT_PROVIDERS={"google": {**google, **kwargs}})

        def social_login(data: dict, **kwargs):
            return self._social_login("google", data, **kwargs)

        # google is trusted for email authentication by default
        self.assertTrue(settings.SOCIALACCOUNT_PROVIDERS["google"]["EMAIL_AUTHENTICATION"])

        self.enterContext(google_settings())

        # older email addresses may not be stored lowercase
        user = self.create_user("bob.smith@temba.io")
        EmailAddress.objects.create(user=user, email="Bob.Smith@temba.io", verified=True, primary=True)

        # social login with an email the provider hasn't verified doesn't connect to the existing user with that email
        request = social_login({"sub": "1001", "email": "bob.smith@temba.io", "email_verified": False})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(user=user).exists())

        # unless the provider is configured as verifying emails
        with google_settings(VERIFIED_EMAIL=True):
            request = social_login({"sub": "1001", "email": "bob.smith@temba.io", "email_verified": False})
            self.assertEqual(str(user.id), request.session["_auth_user_id"])

        SocialAccount.objects.filter(user=user).delete()

        # providers that don't report an email (Google always does, but others like Azure AD may not) are checked for
        # one in other fields, which again is only considered verified if the provider is configured that way
        request = social_login({"sub": "1001", "upn": "bob.smith@temba.io"})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(user=user).exists())

        with google_settings(VERIFIED_EMAIL=True):
            request = social_login({"sub": "1001", "upn": "bob.smith@temba.io"})
            self.assertEqual(str(user.id), request.session["_auth_user_id"])

        SocialAccount.objects.filter(user=user).delete()
        mock_fetch_avatar.reset_mock()

        # social login with a verified email connects the social account to the existing user with that email and logs
        # them in, even if the email case differs
        request = social_login(
            {"sub": "1001", "email": "bob.smith@temba.io", "email_verified": True, "picture": "https://pics.io/bob.jpg"}
        )
        self.assertEqual(str(user.id), request.session["_auth_user_id"])
        self.assertEqual({"1001"}, set(SocialAccount.objects.filter(user=user).values_list("uid", flat=True)))
        mock_fetch_avatar.assert_called_once_with("https://pics.io/bob.jpg")

        self.assertTrue(User.objects.get(id=user.id).has_usable_password())

        # and next time that social account is found directly
        request = social_login({"sub": "1001", "email": "bob.smith@temba.io", "email_verified": True})
        self.assertEqual(str(user.id), request.session["_auth_user_id"])
        self.assertEqual(1, SocialAccount.objects.filter(user=user).count())
        self.assertEqual(1, mock_fetch_avatar.call_count)

        # a provider not trusted for email authentication can't log in as an existing user, even with a verified email
        with google_settings(EMAIL_AUTHENTICATION=False):
            request = social_login({"sub": "1004", "email": "bob.smith@temba.io", "email_verified": True})
            self.assertNotIn("_auth_user_id", request.session)
            self.assertFalse(SocialAccount.objects.filter(uid="1004").exists())

        # a logged in user connecting a social account with another user's email gets it connected to themselves
        social_login(
            {"sub": "1002", "email": "bob.smith@temba.io", "email_verified": True}, process="connect", user=self.admin
        )
        self.assertEqual(self.admin, SocialAccount.objects.get(uid="1002").user)
        self.assertEqual(1, SocialAccount.objects.filter(user=user).count())

        # social login for an email without an existing user doesn't create one, as signup is closed
        request = social_login({"sub": "1003", "email": "sid@temba.io", "email_verified": True})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(User.objects.filter(email__iexact="sid@temba.io").exists())
        self.assertFalse(SocialAccount.objects.filter(uid="1003").exists())

        # even with an invite, if that's for a different email
        invite = Invitation.create(self.org, self.admin, "Sid@temba.io", OrgRole.EDITOR)
        request = social_login({"sub": "1003", "email": "eve@temba.io", "email_verified": True}, invite=invite)
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(User.objects.filter(email__iexact="eve@temba.io").exists())
        self.assertFalse(SocialAccount.objects.filter(uid="1003").exists())

        # but with an invite for that email, signup creates the user, with the email verified by the invite even if the
        # provider didn't verify it, and accepts the invite
        request = social_login({"sub": "1003", "email": "sid@temba.io", "email_verified": False}, invite=invite)
        sid = User.objects.get(email__iexact="sid@temba.io")
        self.assertEqual(str(sid.id), request.session["_auth_user_id"])
        self.assertEqual(sid, SocialAccount.objects.get(uid="1003").user)
        self.assertTrue(sid.emailaddress_set.get(email__iexact="sid@temba.io").verified)
        self.assertEqual(OrgRole.EDITOR, self.org.get_user_role(sid))

        # if the invite is for an email other than the provider's primary, that becomes the user's email.. but signup is
        # closed if that email already belongs to someone else
        invite = Invitation.create(self.org, self.admin, "tom@temba.io", OrgRole.EDITOR)
        other = self.create_user("other@temba.io")
        EmailAddress.objects.create(user=other, email="tom@temba.io", verified=False, primary=False)
        request = social_login(
            {"sub": "1005", "email": "tom@gmail.com", "email_verified": True},
            invite=invite,
            extra_emails=["tom@temba.io"],
        )
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(uid="1005").exists())

        EmailAddress.objects.filter(user=other).delete()

        request = social_login(
            {"sub": "1005", "email": "tom@gmail.com", "email_verified": True},
            invite=invite,
            extra_emails=["tom@temba.io"],
        )
        tom = User.objects.get(email="tom@temba.io")
        self.assertEqual(str(tom.id), request.session["_auth_user_id"])
        self.assertEqual("tom@temba.io", tom.emailaddress_set.get(primary=True, verified=True).email)
        self.assertEqual(OrgRole.EDITOR, self.org.get_user_role(tom))

        # an existing user invited to another workspace, but logging in via a provider that can't connect them by
        # email, also finds signup closed
        invite = Invitation.create(self.org2, self.admin2, "tom@temba.io", OrgRole.EDITOR)
        with google_settings(EMAIL_AUTHENTICATION=False):
            request = social_login(
                {"sub": "1007", "email": "tom@gmail.com", "email_verified": True},
                invite=invite,
                extra_emails=["tom@temba.io"],
            )
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(uid="1007").exists())

        # a user whose email was never verified may have been signed up by someone else, so connecting a social login
        # to them removes their password
        ann = self.create_user("ann@temba.io")
        EmailAddress.objects.create(user=ann, email=ann.email, verified=False, primary=True)
        social_login({"sub": "1006", "email": "ann@temba.io", "email_verified": True})
        self.assertEqual(ann, SocialAccount.objects.get(uid="1006").user)
        self.assertFalse(User.objects.get(id=ann.id).has_usable_password())

    @cleanup(s3=True)
    @override_settings(
        SOCIALACCOUNT_PROVIDERS={"google": {"EMAIL_AUTHENTICATION": True, "APPS": [{"client_id": "1", "secret": "s"}]}}
    )
    @patch("temba.users.models.socket.getaddrinfo")
    @patch("temba.users.models.requests.get")
    def test_social_login_avatar(self, mock_get, mock_getaddrinfo):
        # only picture hosts are faked, as the test's own connections to services need to resolve for real
        def resolves_to(*addresses):
            def getaddrinfo(host, *args, **kwargs):
                if host.endswith("example.com"):
                    return [(None, None, None, "", (a, 443)) for a in addresses]
                return real_getaddrinfo(host, *args, **kwargs)

            mock_getaddrinfo.side_effect = getaddrinfo

        resolves_to("123.123.123.123")

        def create_user(email: str):
            user = self.create_user(email)
            EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
            return user

        def social_login(uid: str, email: str, **extra):
            return self._social_login("google", {"sub": uid, "email": email, "email_verified": True, **extra})

        def image(body=b"IMG", status: int = 200, content_type: str = "image/jpeg", **headers):
            return MockResponse(status, body, headers={"Content-Type": content_type, **headers})

        def assert_not_fetched(uid: str, email: str, picture: str):
            # the login still succeeds, with a warning logged, but the user gets no avatar
            user = create_user(email)
            with self.assertLogs("temba.users.adapter", level="WARNING"):
                request = social_login(uid, email, picture=picture)
            self.assertEqual(str(user.id), request.session["_auth_user_id"])
            user.refresh_from_db()
            self.assertFalse(user.avatar)

        # a provider account without a picture still logs in, without trying to fetch one
        user1 = create_user("ann@temba.io")
        request = social_login("3001", "ann@temba.io")
        self.assertEqual(str(user1.id), request.session["_auth_user_id"])
        mock_get.assert_not_called()

        # as does one whose picture can't be fetched
        mock_get.side_effect = requests.ConnectionError("unreachable")
        assert_not_fetched("3002", "bob@temba.io", "https://example.com/bob.jpg")
        mock_get.assert_called_once_with("https://example.com/bob.jpg", timeout=10, stream=True, allow_redirects=False)
        mock_get.side_effect = None

        # or is an error response or a redirect, neither of which is saved as the avatar
        mock_get.return_value = image("Not Found", status=404)
        assert_not_fetched("3003", "cat@temba.io", "https://example.com/cat.jpg")

        mock_get.return_value = image("", status=302)
        assert_not_fetched("3004", "dan@temba.io", "https://example.com/dan.jpg")

        # or isn't an image
        mock_get.return_value = image("<html></html>", content_type="text/html")
        assert_not_fetched("3005", "eve@temba.io", "https://example.com/eve.jpg")

        # or is too big, whether or not it says so
        with patch("temba.users.models.User.AVATAR_MAX_SIZE", 8):
            mock_get.return_value = image(b"IMAGEDATA")
            assert_not_fetched("3006", "fay@temba.io", "https://example.com/fay.jpg")

            mock_get.return_value = image(b"IMG", **{"Content-Length": "9"})
            assert_not_fetched("3012", "liv@temba.io", "https://example.com/liv.jpg")

        # or takes too long
        with patch("temba.users.models.User.AVATAR_FETCH_TIMEOUT", -1):
            mock_get.return_value = image()
            assert_not_fetched("3013", "max@temba.io", "https://example.com/max.jpg")

        # pictures that aren't HTTPS, or are on hosts with any address that isn't public, aren't requested at all
        mock_get.reset_mock()
        mock_get.return_value = image()

        assert_not_fetched("3007", "gus@temba.io", "http://example.com/gus.jpg")
        assert_not_fetched("3008", "hal@temba.io", "file:///etc/passwd")

        resolves_to("10.0.0.1")
        assert_not_fetched("3009", "ian@temba.io", "https://intranet.example.com/ian.jpg")
        resolves_to("169.254.169.254")
        assert_not_fetched("3010", "jan@temba.io", "https://metadata.example.com/jan.jpg")
        resolves_to("100.64.0.1")
        assert_not_fetched("3014", "ned@temba.io", "https://shared.example.com/ned.jpg")
        resolves_to("123.123.123.123", "::1")
        assert_not_fetched("3015", "oli@temba.io", "https://mixed.example.com/oli.jpg")
        resolves_to("123.123.123.123", "2606:4700:4700::1111")

        mock_get.assert_not_called()

        # otherwise the picture becomes the user's avatar
        user = create_user("kim@temba.io")
        request = social_login("3011", "kim@temba.io", picture="https://example.com/kim.jpg")
        self.assertEqual(str(user.id), request.session["_auth_user_id"])
        user.refresh_from_db()
        self.assertEqual(b"IMG", user.avatar.read())

        # and replaces any avatar they had, whose file is removed
        replaced = user.avatar.name
        mock_get.return_value = image(b"NEW")
        with self.captureOnCommitCallbacks(execute=True):
            user.fetch_avatar("https://example.com/kim2.jpg")
        user.refresh_from_db()
        self.assertNotEqual(replaced, user.avatar.name)
        self.assertEqual(b"NEW", user.avatar.read())
        self.assertFalse(user.avatar.storage.exists(replaced))

    @override_settings(
        SOCIALACCOUNT_PROVIDERS={
            "openid_connect": {
                "APPS": [
                    {
                        "provider_id": "corp",
                        "name": "Corp",
                        "client_id": "1234",
                        "secret": "sesame",
                        "settings": {
                            "server_url": "https://sso.corp.com",
                            "email_authentication": True,
                            "verified_email": ["temba.io"],
                        },
                    }
                ]
            }
        }
    )
    @patch("temba.users.models.User.fetch_avatar")
    def test_social_login_oidc(self, mock_fetch_avatar):
        # the openid_connect provider isn't an installed app, so register it for this test only
        registry.load()
        self.enterContext(patch.dict(registry.provider_map, {OpenIDConnectProvider.id: OpenIDConnectProvider}))

        # OIDC nests the claims under userinfo and id_token, and some providers (e.g. Azure AD) don't send
        # email_verified, so this app is configured as trusted for email authentication and as verifying emails for
        # its own domain
        def social_login(uid: str, claims: dict, id_token_claims: dict = None, invite=None):
            claims = {"sub": uid, **claims}
            id_token = {"sub": uid, **id_token_claims} if id_token_claims is not None else claims
            return self._social_login("corp", {"userinfo": claims, "id_token": id_token}, invite=invite)

        def create_user(email: str):
            user = self.create_user(email)
            EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
            return user

        user = create_user("Bob.Smith@temba.io")

        # the social account is connected to the existing user with that email
        request = social_login("2001", {"email": "bob.smith@temba.io"})
        self.assertEqual(str(user.id), request.session["_auth_user_id"])
        self.assertEqual({"2001"}, set(SocialAccount.objects.filter(user=user).values_list("uid", flat=True)))

        # including when the email is only provided as the upn
        user2 = create_user("ann@temba.io")
        request = social_login("2002", {"upn": "ann@temba.io"})
        self.assertEqual(str(user2.id), request.session["_auth_user_id"])
        self.assertTrue(SocialAccount.objects.filter(user=user2, uid="2002").exists())

        # or the preferred_username
        user3 = create_user("cat@temba.io")
        request = social_login("2003", {"preferred_username": "cat@temba.io"})
        self.assertEqual(str(user3.id), request.session["_auth_user_id"])
        self.assertTrue(SocialAccount.objects.filter(user=user3, uid="2003").exists())

        # or when the userinfo has no email and the upn is only in the id_token, as with Azure AD, whatever its case
        user4 = create_user("dan@temba.io")
        request = social_login("2005", {"name": "Dan"}, {"upn": "Dan@temba.io"})
        self.assertEqual(str(user4.id), request.session["_auth_user_id"])
        self.assertTrue(SocialAccount.objects.filter(user=user4, uid="2005").exists())

        # but not for an email outside the domains the provider is trusted to verify
        user5 = create_user("eve@other.com")
        request = social_login("2006", {"email": "eve@other.com"})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(user=user5).exists())

        # or when email authentication isn't enabled for the provider
        app_settings = settings.SOCIALACCOUNT_PROVIDERS["openid_connect"]["APPS"][0]["settings"]
        with patch.dict(app_settings, {"email_authentication": False}):
            user6 = create_user("fay@temba.io")
            request = social_login("2007", {"email": "fay@temba.io"})
            self.assertNotIn("_auth_user_id", request.session)
            self.assertFalse(SocialAccount.objects.filter(user=user6).exists())

        # and an email without an existing user still finds signup closed
        request = social_login("2004", {"email": "nobody@temba.io"})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(uid="2004").exists())

        # as does a login without any email claims
        request = social_login("2008", {"name": "Nobody"})
        self.assertNotIn("_auth_user_id", request.session)
        self.assertFalse(SocialAccount.objects.filter(uid="2008").exists())

        # but an invited user can signup, with the email from their claims marked as verified
        invitation = Invitation.create(self.org, self.admin, "gus@temba.io", OrgRole.EDITOR)
        request = social_login("2009", {"name": "Gus"}, {"upn": "gus@temba.io"}, invite=invitation)
        gus = User.objects.get(email="gus@temba.io")
        self.assertEqual(str(gus.id), request.session["_auth_user_id"])
        self.assertTrue(SocialAccount.objects.filter(user=gus, uid="2009").exists())
        self.assertTrue(
            EmailAddress.objects.filter(user=gus, email="gus@temba.io", verified=True, primary=True).exists()
        )

        # without that configuration, emails aren't trusted to connect to existing users
        app = settings.SOCIALACCOUNT_PROVIDERS["openid_connect"]["APPS"][0]
        with override_settings(
            SOCIALACCOUNT_PROVIDERS={
                "openid_connect": {"APPS": [{**app, "settings": {"server_url": "https://sso.corp.com"}}]}
            }
        ):
            user7 = create_user("hal@temba.io")
            request = social_login("2010", {"email": "hal@temba.io"})
            self.assertNotIn("_auth_user_id", request.session)
            self.assertFalse(SocialAccount.objects.filter(user=user7).exists())

            request = social_login("2010", {"upn": "hal@temba.io"})
            self.assertNotIn("_auth_user_id", request.session)
            self.assertFalse(SocialAccount.objects.filter(user=user7).exists())

        # none of these accounts had a picture, so none was fetched
        mock_fetch_avatar.assert_not_called()

    def test_signup(self):
        signup_url = reverse("account_signup")

        # signup without an invite is closed
        response = self.client.get(signup_url)
        self.assertContains(response, "Sign Up Closed")

        # we also need to ensure they can't post
        response = self.client.post(
            signup_url,
            {
                "first_name": "Bobby",
                "last_name": "Burgers",
                "password1": "arstqwfp",
                "email": "bobbyburgers@burgers.com",
            },
        )
        self.assertContains(response, "Sign Up Closed")

        # but we still need to be able to accept an invite
        invitation = Invitation.create(self.org, self.admin, "bob@textit.com", OrgRole.ADMINISTRATOR)
        invite_signup = f"{signup_url}?invite={invitation.secret}"

        response = self.client.get(invite_signup)
        self.assertNotContains(response, "Sign Up Closed")

        # and we should be able to post - to the bare URL as browsers do, relying on the invite secret stored in the
        # session by the GET above.. and we handle tampering with the invite
        response = self.client.post(
            signup_url,
            {
                "first_name": "Bobby",
                "last_name": "Burgers",
                "email": "bobbyburgers@burgers.com",
                "password1": "arstqwfp",
            },
            follow=True,
        )

        # should get signed up, logged in and redirected to inbox
        self.assertNotContains(response, "Sign Up Closed")
        self.assertContains(response, "temba-msg-list")

        # make sure we didn't honor the tampered email
        self.assertFalse(User.objects.filter(email="bobbyburgers@burgers.com").exists())

        # we should now have a new user with the invitation email
        user = User.objects.filter(email="bob@textit.com").first()
        self.assertIsNotNone(user)

        email = user.emailaddress_set.all().first()
        self.assertTrue(email.verified)

        # posting with the invite only in the query string, without the GET that stores it in the session, still
        # enforces its email
        self.client.logout()
        invitation = Invitation.create(self.org, self.admin, "sam@textit.com", OrgRole.EDITOR)
        self.client.post(
            f"{signup_url}?invite={invitation.secret}",
            {"first_name": "Sam", "last_name": "Spoof", "email": "victim@burgers.com", "password1": "arstqwfp"},
        )
        self.assertFalse(User.objects.filter(email="victim@burgers.com").exists())
        self.assertTrue(User.objects.filter(email="sam@textit.com").exists())

        # and the page shows that invite, rather than one in the session
        self.client.logout()
        invitation2 = Invitation.create(self.org, self.admin, "tim@textit.com", OrgRole.EDITOR)
        invitation3 = Invitation.create(self.org, self.admin, "tia@textit.com", OrgRole.EDITOR)
        self.client.get(f"{signup_url}?invite={invitation2.secret}")
        response = self.client.post(f"{signup_url}?invite={invitation3.secret}", {"first_name": "Tia"})
        self.assertEqual(invitation3, response.context["invite"])
