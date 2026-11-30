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
        choose_url = reverse("orgs.org_choose")
        switch_url = reverse("orgs.org_switch")
        mfa_url = reverse("mfa_index")
        notice = "Nyaruka requires two-factor authentication. Enable it on your account to continue."

        self.org.config[Org.CONFIG_REQUIRE_MFA] = True
        self.org.save(update_fields=("config",))

        # users without MFA are sent to set it up, by views which do their own permission checking too
        self.login(self.editor, choose_org=self.org)
        self.assertRedirect(self.client.get(create_url), mfa_url)
        self.assertRedirect(self.client.post(create_url, {"name": "Sales"}), mfa_url)
        self.assertRedirect(self.client.get(start_url), mfa_url)

        # where they're told why, however they got there
        self.assertContains(self.client.get(mfa_url), notice)
        self.assertContains(self.client.get(create_url, follow=True, HTTP_X_TEMBA_SPA="1"), notice)
        self.assertNotContains(self.client.get(mfa_url), "Switch Workspace")

        # the pages for their account and those not specific to a workspace still work
        self.assertContains(self.client.get(reverse("orgs.user_edit")), notice)
        self.assertEqual(200, self.client.get(reverse("public.public_index")).status_code)

        # with only that workspace, choosing one takes them back to it
        self.assertRedirect(self.client.get(choose_url), start_url)
        self.assertEqual(self.org.id, self.client.session["org_id"])

        # but with another which doesn't require it, they're offered that and it's chosen - even tho it's the one
        # requiring it that they were last seen in
        self.org2.add_user(self.editor, OrgRole.EDITOR)
        self.org2.get_membership(self.editor).record_seen()
        self.client.get(create_url)

        self.assertContains(self.client.get(mfa_url), "Switch Workspace")
        self.assertRedirect(self.client.get(choose_url), start_url)
        self.assertEqual(self.org2.id, self.client.session["org_id"])
        self.assertEqual(200, self.client.get(create_url).status_code)
        self.assertNotContains(self.client.get(mfa_url), notice)

        # they can switch explicitly too
        self.login(self.editor, choose_org=self.org)
        self.assertEqual(200, self.client.get(switch_url).status_code)
        self.client.post(switch_url, {"other_org": self.org2.id})
        self.assertEqual(200, self.client.get(create_url).status_code)

        # users whose email domain can only login with SSO are left to their identity provider, but only if that's how
        # they logged in to this session
        with override_settings(SSO_ONLY_DOMAINS={"TextIt.com": "Use SSO"}):
            self.login(self.editor, choose_org=self.org)
            self.assertRedirect(self.client.get(create_url), mfa_url)

            self.login_with_sso(self.editor, choose_org=self.org)
            self.assertEqual(200, self.client.get(create_url).status_code)

        # a session that logged in with SSO needs it like any other if its domain isn't SSO only
        self.assertRedirect(self.client.get(create_url), mfa_url)

        # users with MFA are fine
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

        # staff who are members of the org do, tho they can still use the staff tools
        self.org.add_user(self.customer_support, OrgRole.ADMINISTRATOR)
        self.assertRedirect(self.client.get(create_url), mfa_url)
        self.assertEqual(200, self.client.get(reverse("staff.org_list")).status_code)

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
