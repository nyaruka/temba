from allauth.mfa.models import Authenticator

from django.contrib.auth.models import Group
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from temba.ai.models import LLM, Agent
from temba.ai.types.openai.type import OpenAIType
from temba.contacts.models import Contact
from temba.orgs.models import Org, OrgMembership, OrgRole
from temba.tests import CRUDLTestMixin, TembaTest
from temba.utils.views.mixins import TEMBA_MENU_SELECTION


class OrgCRUDLTest(TembaTest, CRUDLTestMixin):
    def test_read(self):
        read_url = reverse("staff.org_read", args=[self.org.id])

        # make our second org a child
        self.org2.parent = self.org
        self.org2.save(update_fields=("parent",))

        response = self.assertStaffOnly(read_url)

        # we should have a child in our context
        self.assertEqual(1, len(response.context["children"]))

        # we should have options to restrict and suspend, but not to flag
        self.assertContentMenu(
            read_url, self.customer_support, ["Edit", "Restrict", "Suspend", "Verify", "-", "Service"]
        )

        # a flagged org can only be unflagged, not reactivated
        self.org.flag()

        self.assertContentMenu(read_url, self.customer_support, ["Edit", "Suspend", "Unflag", "Verify", "-", "Service"])
        self.assertContains(self.client.get(read_url), "Flagged")

        self.org.unflag()
        self.org.restrict(Org.RESTRICTED_STAFF)

        self.assertContentMenu(
            read_url, self.customer_support, ["Edit", "Suspend", "Reactivate", "Verify", "-", "Service"]
        )
        self.assertContains(self.client.get(read_url), "Restricted")

        self.org.suspend()

        self.assertContentMenu(read_url, self.customer_support, ["Edit", "Reactivate", "Verify", "-", "Service"])
        self.assertContains(self.client.get(read_url), "Suspended")

        # a child can have its own status, unaffected by its parent's suspension by staff
        child_url = reverse("staff.org_read", args=[self.org2.id])
        self.assertContentMenu(
            child_url, self.customer_support, ["Edit", "Restrict", "Suspend", "Verify", "-", "Service"]
        )

        # no menu for inactive orgs
        self.org.deleted_on = timezone.now()
        self.org.save(update_fields=("deleted_on",))
        self.assertContentMenu(read_url, self.customer_support, [])

    def test_list_and_update(self):
        self.setUpLocations()

        manage_url = reverse("staff.org_list")
        update_url = reverse("staff.org_update", args=[self.org.id])

        self.assertStaffOnly(manage_url)
        self.assertStaffOnly(update_url)

        def assertOrgFilter(query: str, expected_orgs: list):
            response = self.client.get(manage_url + query)
            self.assertIsNotNone(response.headers.get(TEMBA_MENU_SELECTION, None))
            self.assertEqual(expected_orgs, list(response.context["object_list"]))

        assertOrgFilter("", [self.org2, self.org])
        assertOrgFilter("?filter=all", [self.org2, self.org])
        assertOrgFilter("?filter=xxxx", [self.org2, self.org])
        assertOrgFilter("?filter=flagged", [])
        assertOrgFilter("?filter=anon", [])
        assertOrgFilter("?filter=internal", [])
        assertOrgFilter("?filter=restricted", [])
        assertOrgFilter("?filter=suspended", [])
        assertOrgFilter("?filter=verified", [])

        self.org.flag()

        assertOrgFilter("?filter=flagged", [self.org])

        self.org2.verify()

        assertOrgFilter("?filter=verified", [self.org2])

        assertOrgFilter("?filter=restricted", [self.org])

        self.org.unflag()
        self.org.restrict(Org.RESTRICTED_STAFF)

        assertOrgFilter("", [self.org2, self.org])
        assertOrgFilter("?filter=flagged", [])
        assertOrgFilter("?filter=restricted", [self.org])
        assertOrgFilter("?filter=suspended", [])

        self.org.suspend()

        assertOrgFilter("", [self.org2, self.org])
        assertOrgFilter("?filter=xxxx", [self.org2])
        assertOrgFilter("?filter=flagged", [])
        assertOrgFilter("?filter=restricted", [])
        assertOrgFilter("?filter=suspended", [self.org])

        self.org.reactivate()

        # and can go to our org
        response = self.client.get(update_url)
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            [
                "name",
                "features",
                "is_anon",
                "admin_groups",
                "agents_limit",
                "channels_limit",
                "contacts_limit",
                "fields_limit",
                "flows_limit",
                "globals_limit",
                "groups_limit",
                "knowledge_limit",
                "labels_limit",
                "llms_limit",
                "teams_limit",
                "topics_limit",
                "triggers_limit",
                "is_internal",
                "loc",
            ],
            list(response.context["form"].fields.keys()),
        )

        # every limit type shows its default as the placeholder
        form = response.context["form"]
        self.assertEqual("10", form.fields["channels_limit"].widget.attrs["placeholder"])
        self.assertEqual("10000000", form.fields["contacts_limit"].widget.attrs["placeholder"])
        self.assertEqual("10000", form.fields["flows_limit"].widget.attrs["placeholder"])

        # make some changes to our org
        response = self.client.post(
            update_url,
            {
                "name": "Temba II",
                "features": ["new_orgs"],
                "is_anon": False,
                "is_internal": True,
                "channels_limit": 20,
                "contacts_limit": 100_000,
                "fields_limit": 300,
                "flows_limit": "",
                "globals_limit": "",
                "groups_limit": 400,
                "knowledge_limit": "",
                "labels_limit": "",
                "llms_limit": "",
                "teams_limit": "",
                "topics_limit": "",
            },
        )
        self.assertEqual(302, response.status_code)

        self.org.refresh_from_db()
        self.assertEqual("Temba II", self.org.name)
        self.assertEqual(["new_orgs"], self.org.features)
        self.assertTrue(self.org.is_internal)
        self.assertEqual(self.org.get_limit(Org.LIMIT_FIELDS), 300)
        self.assertEqual(self.org.get_limit(Org.LIMIT_GLOBALS), 250)  # uses default
        self.assertEqual(self.org.get_limit(Org.LIMIT_GROUPS), 400)
        self.assertEqual(self.org.get_limit(Org.LIMIT_CHANNELS), 20)
        self.assertEqual(self.org.get_limit(Org.LIMIT_CONTACTS), 100_000)

        # limits left blank aren't recorded on the org
        self.assertEqual({"channels": 20, "contacts": 100_000, "fields": 300, "groups": 400}, self.org.limits)

        # internal workspaces can be filtered on and are labelled as such
        assertOrgFilter("?filter=internal", [self.org])
        internal_label = '<temba-label icon="workspace"'
        self.assertContains(self.client.get(reverse("staff.org_read", args=[self.org.id])), internal_label)
        self.assertNotContains(self.client.get(reverse("staff.org_read", args=[self.org2.id])), internal_label)

        # admin groups are limited to those configured for the deployment
        global_admins = self.create_admin_group("Global Admins")
        other_admins = self.create_admin_group("Other Admins")

        with override_settings(ADMIN_GROUPS=("Global Admins",)):
            response = self.client.get(update_url)
            self.assertEqual([global_admins], list(response.context["form"].fields["admin_groups"].queryset))

            response = self.client.post(
                update_url, {"name": "Temba II", "is_anon": False, "admin_groups": [other_admins.id]}
            )
            self.assertFormError(
                response.context["form"],
                "admin_groups",
                f"Select a valid choice. {other_admins.id} is not one of the available choices.",
            )

            response = self.client.post(
                update_url, {"name": "Temba II", "is_anon": False, "admin_groups": [global_admins.id]}
            )
            self.assertEqual(302, response.status_code)

        self.assertEqual([global_admins], list(self.org.admin_groups.all()))

        # and clearing a limit removes it, so it falls back to the default
        response = self.client.post(
            update_url,
            {
                "name": "Temba II",
                "features": ["new_orgs"],
                "is_anon": False,
                "channels_limit": 20,
                "contacts_limit": "",
                "fields_limit": 300,
                "flows_limit": "",
                "globals_limit": "",
                "groups_limit": 400,
                "knowledge_limit": "",
                "labels_limit": "",
                "llms_limit": "",
                "teams_limit": "",
                "topics_limit": "",
            },
        )
        self.assertEqual(302, response.status_code)

        self.org.refresh_from_db()
        self.assertEqual({"channels": 20, "fields": 300, "groups": 400}, self.org.limits)
        self.assertEqual(self.org.get_limit(Org.LIMIT_CONTACTS), 10_000_000)

        # staff can't flag an org
        response = self.client.post(update_url, {"action": "flag"})
        self.assertEqual(400, response.status_code)

        # but can unflag one
        self.org.flag()
        self.client.post(update_url, {"action": "unflag"})
        self.org.refresh_from_db()
        self.assertFalse(self.org.is_flagged)

        # restrict org
        self.client.post(update_url, {"action": "restrict"})
        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_RESTRICTED, self.org.status)

        # suspending isn't an update action
        response = self.client.post(update_url, {"action": "suspend"})
        self.assertEqual(400, response.status_code)

        self.org.suspend(Org.RESTRICTED_STAFF)

        # reactivate org
        self.client.post(update_url, {"action": "reactivate"})
        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_ACTIVE, self.org.status)

        # verify
        self.client.post(update_url, {"action": "verify"})
        self.org.refresh_from_db()
        self.assertTrue(self.org.is_verified)

    def test_suspend(self):
        suspend_url = reverse("staff.org_suspend", args=[self.org.id])

        self.assertStaffOnly(suspend_url)

        # staff are warned that queued messages will be cancelled
        response = self.requestView(suspend_url, self.customer_support)
        self.assertContains(response, "will cancel any messages waiting to be sent")

        response = self.requestView(suspend_url, self.customer_support, post_data={})
        self.assertRedirect(response, reverse("staff.org_read", args=[self.org.id]))

        self.org.refresh_from_db()
        self.assertEqual(Org.STATUS_SUSPENDED, self.org.status)
        self.assertEqual(Org.RESTRICTED_STAFF, self.org.status_reason)

    def test_service(self):
        service_url = reverse("staff.org_service")
        inbox_url = reverse("msgs.msg_inbox")

        # without logging in, try to service our main org
        response = self.client.get(service_url, {"other_org": self.org.id, "next": inbox_url})
        self.assertLoginRedirect(response)

        response = self.client.post(service_url, {"other_org": self.org.id})
        self.assertLoginRedirect(response)

        # try logging in with a normal user
        self.login(self.admin)

        # same thing, no permission
        response = self.client.get(service_url, {"other_org": self.org.id, "next": inbox_url})
        self.assertPermissionDenied(response)

        response = self.client.post(service_url, {"other_org": self.org.id})
        self.assertPermissionDenied(response)

        # ok, log in as our cs rep
        self.login(self.customer_support)

        # getting invalid org, has no service form
        response = self.client.get(service_url, {"other_org": 325253256, "next": inbox_url})
        self.assertContains(response, "Invalid org")

        # posting invalid org takes you back out
        response = self.client.post(service_url, {"other_org": 325253256})
        self.assertRedirect(response, reverse("staff.org_list"))

        # then service our org
        response = self.client.get(service_url, {"other_org": self.org.id})
        self.assertContains(response, "You are about to service the workspace, <b>Nyaruka</b>.")

        # requesting a next page has a slightly different message
        response = self.client.get(service_url, {"other_org": self.org.id, "next": inbox_url})
        print(inbox_url)
        self.assertContains(response, "The page you are requesting belongs to a different workspace, <b>Nyaruka</b>.")

        response = self.client.post(service_url, {"other_org": self.org.id})
        self.assertRedirect(response, "/org/start/")
        self.assertEqual(str(self.org.uuid), self.client.session["org_uuid"])
        self.assertEqual(self.org.id, self.client.session["org_id"])

        # specify redirect_url
        response = self.client.post(service_url, {"other_org": self.org.id, "next": "/flow/"})
        self.assertRedirect(response, "/flow/")

        # try to create a new contact (should fail because servicing staff can't POST)
        response = self.client.post(
            reverse("contacts.contact_create"), data={"name": "Ben Haggerty", "phone": "0788123123"}
        )
        self.assertEqual(403, response.status_code)

        # but should be able to export
        response = self.client.post(reverse("contacts.contact_export"))
        self.assertEqual(200, response.status_code)

        response = self.client.post(reverse("tickets.ticket_export"))
        self.assertEqual(200, response.status_code)

        # become super user
        self.customer_support.is_superuser = True
        self.customer_support.save(update_fields=("is_superuser",))

        # now it should work
        response = self.client.post(
            reverse("contacts.contact_create"), data={"name": "Ben Haggerty", "phone": "0788123123"}
        )
        self.assertEqual(200, response.status_code)

        contact = Contact.objects.get(urns__path="+250788123123", org=self.org)
        self.assertEqual(self.customer_support, contact.created_by)
        self.assertEqual(str(self.org.uuid), self.client.session["org_uuid"])
        self.assertEqual(self.org.id, self.client.session["org_id"])

        # stop servicing
        response = self.client.post(service_url, {})
        self.assertRedirect(response, reverse("staff.org_list"))
        self.assertIsNone(self.client.session["org_uuid"])
        self.assertIsNone(self.client.session["org_id"])


class UserCRUDLTest(TembaTest, CRUDLTestMixin):
    def test_list(self):
        list_url = reverse("staff.user_list")

        self.assertStaffOnly(list_url)

        # agents' users aren't listed
        llm = LLM.create(self.org, self.admin, OpenAIType(), "gpt-5.4-mini", "GPT", {})
        Agent.create(self.org, self.admin, name="Wren", llm=llm, instructions="")

        response = self.requestView(list_url, self.customer_support)
        self.assertEqual(8, len(response.context["object_list"]))
        self.assertEqual("/staff/users/all", response.headers[TEMBA_MENU_SELECTION])

        response = self.requestView(list_url + "?filter=staff", self.customer_support)
        self.assertEqual({self.customer_support}, set(response.context["object_list"]))

        self.assertEqual("/staff/users/staff", response.headers[TEMBA_MENU_SELECTION])

        # unknown filters are ignored
        response = self.requestView(list_url + "?filter=xxxx", self.customer_support)
        self.assertEqual(8, len(response.context["object_list"]))

        response = self.requestView(list_url + "?search=admin@textit.com", self.customer_support)
        self.assertEqual({self.admin}, set(response.context["object_list"]))

        response = self.requestView(list_url + "?search=admin@textit.com", self.customer_support)
        self.assertEqual({self.admin}, set(response.context["object_list"]))

        response = self.requestView(list_url + "?search=Andy", self.customer_support)
        self.assertEqual({self.admin}, set(response.context["object_list"]))

    def test_read(self):
        read_url = reverse("staff.user_read", args=[self.editor.id])

        # this is a customer support only view
        self.assertStaffOnly(read_url)

        # we should have option to unverify
        self.assertContentMenu(read_url, self.customer_support, ["Edit", "Unverify", "Delete"])

        self.editor.set_verified(False)
        Authenticator.objects.create(user_id=self.editor.id, type=Authenticator.Type.TOTP, data={"secret": "sesame"})

        self.assertContentMenu(read_url, self.customer_support, ["Edit", "Verify", "Disable MFA", "Delete"])

    def test_update(self):
        update_url = reverse("staff.user_update", args=[self.editor.id])

        # this is a customer support only view
        self.assertStaffOnly(update_url)

        response = self.requestView(update_url, self.customer_support)
        self.assertEqual(200, response.status_code)

        global_admins = self.create_admin_group("Global Admins")
        editors = Group.objects.get(name="Editors")

        response = self.requestView(
            update_url,
            self.customer_support,
            post_data={
                "email": "eddy@textit.com",
                "first_name": "Edward",
                "last_name": "",
                "groups": [global_admins.id, editors.id],
            },
        )
        self.assertEqual(302, response.status_code)

        self.editor.refresh_from_db()
        self.assertEqual("eddy@textit.com", self.editor.email)
        self.assertEqual("Edward", self.editor.first_name)
        self.assertEqual("", self.editor.last_name)
        self.assertEqual({global_admins, editors}, set(self.editor.groups.all()))

        self.editor.set_verified(True)

        # submit with one less group, and the same email in a different case which shouldn't unverify them
        response = self.requestView(
            update_url,
            self.customer_support,
            post_data={
                "email": "Eddy@TextIt.com",
                "new_password": "Asdf1234",
                "first_name": "Edward",
                "last_name": "",
                "groups": [global_admins.id],
            },
        )
        self.assertEqual(302, response.status_code)

        self.editor.refresh_from_db()
        self.assertEqual("eddy@textit.com", self.editor.email)
        self.assertEqual("Edward", self.editor.first_name)
        self.assertEqual("", self.editor.last_name)
        self.assertEqual({global_admins}, set(self.editor.groups.all()))
        self.assertTrue(self.editor.is_verified())

        # unverify user
        self.client.post(update_url, {"action": "unverify"})
        self.editor.refresh_from_db()
        self.assertFalse(self.editor.is_verified())

        # verify user
        self.client.post(update_url, {"action": "verify"})
        self.editor.refresh_from_db()
        self.assertTrue(self.editor.is_verified())

        Authenticator.objects.create(user_id=self.editor.id, type=Authenticator.Type.TOTP, data={"secret": "sesame"})
        self.assertTrue(self.editor.is_mfa_enabled)

        # disable MFA for user
        self.client.post(update_url, {"action": "disable-mfa"})
        self.editor.refresh_from_db()
        self.assertFalse(self.editor.is_mfa_enabled)

    def test_delete(self):
        delete_url = reverse("staff.user_delete", args=[self.editor.id])

        # this is a customer support only view
        self.assertStaffOnly(delete_url)

        response = self.requestView(delete_url, self.customer_support)
        self.assertEqual(200, response.status_code)
        self.assertNotContains(response, "Nyaruka")  # editor doesn't own this org

        # make editor the owner of the org
        OrgMembership.objects.filter(org=self.org, role_code=OrgRole.ADMINISTRATOR.code).delete()
        OrgMembership.objects.filter(org=self.org, role_code=OrgRole.OPERATOR.code).delete()

        response = self.requestView(delete_url, self.customer_support)
        self.assertEqual(200, response.status_code)
        self.assertContains(response, "Nyaruka")

        response = self.requestView(delete_url, self.customer_support, post_data={})
        self.assertEqual(reverse("staff.user_list"), response["X-Temba-Success"])

        self.editor.refresh_from_db()
        self.assertFalse(self.editor.is_active)

        self.org.refresh_from_db()
        self.assertIsNotNone(self.org.deleted_on)
