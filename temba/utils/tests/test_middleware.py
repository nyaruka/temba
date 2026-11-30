from allauth.mfa.models import Authenticator

from django.conf import settings
from django.test import override_settings
from django.urls import reverse

from temba.orgs.models import Org, OrgRole
from temba.tests import TembaTest, override_brand


class MiddlewareTest(TembaTest):
    def test_org(self):
        index_url = reverse("public.public_index")

        response = self.client.get(index_url)
        self.assertFalse(response.has_header("X-Temba-Workspace"))

        # if a user has a single org, that becomes the current org
        self.login(self.admin)

        response = self.client.get(index_url)
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])

        # add them to another org
        self.org2.add_user(self.admin, OrgRole.ADMINISTRATOR)

        # we'll still have the original org
        response = self.client.get(index_url)
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])

        # but when we login again, it'll select the newest org
        self.login(self.admin)
        response = self.client.get(index_url)
        self.assertEqual(str(self.org2.uuid), response["X-Temba-Workspace"])

        # org will be read from session if set
        s = self.client.session
        s.update({"org_id": self.org.id})
        s.save()

        response = self.client.get(index_url)
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])

        # org can be sent as a header too and we check it matches
        response = self.client.post(reverse("flows.flow_create"), {}, headers={"X-Temba-Workspace": str(self.org.uuid)})
        self.assertEqual(200, response.status_code)

        response = self.client.post(
            reverse("flows.flow_create"), {}, headers={"X-Temba-Workspace": str(self.org2.uuid)}
        )
        self.assertEqual(403, response.status_code)

        # and a mismatch says which workspace the session is actually in
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])

        self.login(self.customer_support)

        # our staff user doesn't have a default org
        response = self.client.get(index_url)
        self.assertFalse(response.has_header("X-Temba-Workspace"))

        # but they can specify an org to service as a header
        response = self.client.get(index_url, headers={"X-Temba-Service-Org": str(self.org.id)})
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])

        response = self.client.get(index_url)
        self.assertFalse(response.has_header("X-Temba-Workspace"))

        # members of an org's admin groups can access it without a membership
        group_admin = self.create_user("gad@textit.com")
        self.create_admin_group("Global Admins", orgs=[self.org2], users=[group_admin])
        self.login(group_admin, choose_org=self.org2)

        response = self.client.get(index_url)
        self.assertEqual(str(self.org2.uuid), response["X-Temba-Workspace"])

        self.login(self.editor)

        response = self.client.get(index_url)
        self.assertEqual(str(self.org.uuid), response["X-Temba-Workspace"])
        # non-staff can't specify a different org from their own
        response = self.client.get(index_url, headers={"X-Temba-Service-Org": str(self.org2.id)})
        self.assertNotEqual(str(self.org2.uuid), response["X-Temba-Workspace"])

    def test_require_mfa(self):
        create_url = reverse("tickets.topic_create")
        start_url = reverse("orgs.org_start")
        mfa_url = reverse("mfa_index")
        switch_url = reverse("orgs.org_switch")

        self.org.config[Org.CONFIG_REQUIRE_MFA] = True
        self.org.save(update_fields=("config",))
        self.org2.add_user(self.editor, OrgRole.EDITOR)

        # users without MFA are sent to set it up, by views which do their own permission checking too
        self.login(self.editor, choose_org=self.org)
        self.assertRedirect(self.client.get(create_url), mfa_url)
        self.assertRedirect(self.client.post(create_url, {"name": "Sales"}), mfa_url)
        self.assertRedirect(self.client.get(start_url), mfa_url)

        # and are only told why once however many requests were redirected
        response = self.client.get(mfa_url)
        self.assertEqual(
            ["Nyaruka requires two-factor authentication. Enable it on your account to continue."],
            [str(m) for m in response.context["messages"]],
        )

        # the pages for their account and for changing workspace still work
        self.assertEqual(200, self.client.get(reverse("orgs.user_edit")).status_code)
        self.assertRedirect(self.client.get(reverse("orgs.org_choose")), reverse("orgs.org_start"))
        self.assertEqual(200, self.client.get(reverse("public.public_index")).status_code)
        self.assertEqual(200, self.client.get(switch_url).status_code)

        # so they can switch to a workspace that doesn't require it
        self.client.post(switch_url, {"other_org": self.org2.id})
        self.assertEqual(200, self.client.get(create_url).status_code)

        # users whose email domain can only login with SSO are left to their identity provider
        self.login(self.editor, choose_org=self.org)
        with override_settings(SSO_ONLY_DOMAINS={"TextIt.com": "Use SSO"}):
            self.assertEqual(200, self.client.get(create_url).status_code)

        # as are users with MFA
        Authenticator.objects.create(user=self.editor, type=Authenticator.Type.TOTP, data={"secret": "sesame"})
        self.assertEqual(200, self.client.get(create_url).status_code)

        # members of an org's admin groups need it too
        group_admin = self.create_user("gad@textit.com")
        self.create_admin_group("Global Admins", orgs=[self.org], users=[group_admin])
        self.login(group_admin, choose_org=self.org)
        self.assertRedirect(self.client.get(create_url), mfa_url)

        # but not staff servicing the org
        self.login(self.customer_support, choose_org=self.org)
        self.assertEqual(200, self.client.get(create_url).status_code)

    def test_redirect(self):
        self.assertNotRedirect(self.client.get(reverse("public.public_index")), None)

        # now set our brand to redirect
        with override_brand(redirect="/redirect"):
            self.assertRedirect(self.client.get(reverse("public.public_index")), "/redirect")

    def test_language(self):
        def assert_text(text: str):
            self.assertContains(self.client.get(settings.LOGIN_URL, follow=True), text)

        # default is English
        assert_text("continue?")

        # can be overridden in Django settings
        with override_settings(DEFAULT_LANGUAGE="es"):
            assert_text("continuar?")

        # if we have an authenticated user, their setting takes priority
        self.login(self.admin)

        self.admin.language = "fr"
        self.admin.save(update_fields=("language",))

        assert_text("continuer?")
