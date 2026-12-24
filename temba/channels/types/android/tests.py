import json
from unittest.mock import call

from django.test.utils import override_settings
from django.urls import reverse

from temba import mailroom
from temba.contacts.models import URN
from temba.orgs.models import Org
from temba.tests import CRUDLTestMixin, MockResponse, TembaTest, mock_mailroom
from temba.users.models import User

from ...models import Channel


class AndroidTypeTest(TembaTest, CRUDLTestMixin):
    def test_claim(self):
        # remove our explicit country so it needs to be derived from channels
        self.org.root_location = None
        self.org.timezone = "UTC"
        self.org.save(update_fields=("root_location", "timezone"))

        Channel.objects.all().delete()

        reg_data = dict(
            cmds=[
                dict(cmd="fcm", fcm_id="FCM111", uuid="34c00a4c-e5b2-437e-9df5-9d20e3d80877"),
                dict(cmd="status", cc="RW", dev="Nexus"),
            ]
        )

        # must be a post
        response = self.client.get(reverse("register"), content_type="application/json")
        self.assertEqual(500, response.status_code)

        # try a legit register
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        self.assertEqual(200, response.status_code)

        android1 = Channel.objects.get()
        self.assertIsNone(android1.org)
        self.assertIsNone(android1.address)
        self.assertEqual(android1.name, "Nexus")
        self.assertEqual(android1.country, "RW")
        self.assertEqual(android1.device, "Nexus")
        self.assertEqual(android1.config["FCM_ID"], "FCM111")
        self.assertEqual(str(android1.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertTrue(android1.secret)
        self.assertTrue(android1.claim_code)
        self.assertEqual(android1.created_by, User.get_system_user())

        # check channel JSON in response
        response_json = response.json()
        self.assertEqual(
            response_json,
            dict(
                cmds=[
                    dict(
                        cmd="reg",
                        relayer_claim_code=android1.claim_code,
                        relayer_secret=android1.secret,
                        relayer_id=android1.id,
                    )
                ]
            ),
        )

        # try registering again with same details
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        self.assertEqual(response.status_code, 200)

        android1 = Channel.objects.get()
        response_json = response.json()

        self.assertEqual(
            response_json,
            dict(
                cmds=[
                    dict(
                        cmd="reg",
                        relayer_claim_code=android1.claim_code,
                        relayer_secret=android1.secret,
                        relayer_id=android1.id,
                    )
                ]
            ),
        )

        # view claim page
        self.login(self.admin)
        response = self.client.get(reverse("channels.types.android.claim"))
        self.assertContains(response, "https://app.rapidpro.io/android/")

        # try to claim as non-admin
        self.login(self.operator)
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=android1.claim_code, phone_number="0788123123")
        )
        self.assertPermissionDenied(response)

        # try to claim with an invalid phone number
        self.login(self.admin)
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=android1.claim_code, phone_number="078123")
        )
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context["form"], "phone_number", "Invalid phone number, try again.")

        # Add a Dialog360 whatsapp channel and bulk sender channel that should not block us to claim an Android channel
        channel = self.create_channel(
            "D3C",
            "360Dialog channel",
            address="+250788123123",
            country="RW",
            schemes=[URN.WHATSAPP_SCHEME],
            config={
                Channel.CONFIG_BASE_URL: "https://example.com/whatsapp",
                Channel.CONFIG_AUTH_TOKEN: "123456789",
            },
        )
        self.create_channel("NX", "", "+250788123123", country="RW", role=Channel.ROLE_SEND)

        # claim our channel
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=android1.claim_code, phone_number="0788123123")
        )

        # redirect to the channel list
        self.assertRedirect(response, reverse("channels.channel_list"))

        # channel is updated with org details and claim code is now blank
        android1.refresh_from_db()
        secret = android1.secret
        self.assertEqual(android1.org, self.org)
        self.assertEqual(android1.address, "+250788123123")  # normalized
        self.assertEqual(android1.config["FCM_ID"], "FCM111")
        self.assertEqual(str(android1.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertFalse(android1.claim_code)

        # try having a device register again
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        self.assertEqual(response.status_code, 200)

        # should return same channel but with a new claim code and secret
        android1.refresh_from_db()
        self.assertEqual(android1.org, self.org)
        self.assertEqual(android1.address, "+250788123123")
        self.assertEqual(android1.config["FCM_ID"], "FCM111")
        self.assertEqual(str(android1.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertIsNone(android1.deleted_on)
        self.assertTrue(android1.claim_code)
        self.assertNotEqual(android1.secret, secret)

        # should be able to claim again
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=android1.claim_code, phone_number="0788123123")
        )
        self.assertRedirect(response, reverse("channels.channel_list"))

        # try having a device register yet again with new FCM ID
        reg_data["cmds"][0]["fcm_id"] = "FCM222"
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        self.assertEqual(response.status_code, 200)

        # should return same channel but with FCM updated
        android1.refresh_from_db()
        self.assertEqual(android1.org, self.org)
        self.assertEqual(android1.address, "+250788123123")
        self.assertEqual(android1.config["FCM_ID"], "FCM222")
        self.assertEqual(str(android1.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertIsNone(android1.deleted_on)

        # we can claim again with new phone number
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=android1.claim_code, phone_number="+250788123124")
        )
        self.assertRedirect(response, reverse("channels.channel_list"))

        android1.refresh_from_db()
        self.assertEqual(android1.org, self.org)
        self.assertEqual(android1.address, "+250788123124")
        self.assertEqual(android1.config["FCM_ID"], "FCM222")
        self.assertEqual(str(android1.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertIsNone(android1.deleted_on)

        # soft delete and then register with same details and claim again
        old_uuid = android1.uuid
        android1.soft_delete(self.admin)

        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        claim_code = response.json()["cmds"][0]["relayer_claim_code"]
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=claim_code, phone_number="+250788123124")
        )
        self.assertRedirect(response, reverse("channels.channel_list"))

        android1.refresh_from_db()

        self.assertNotEqual(android1.uuid, old_uuid)  # inactive channel now has new UUID

        # and we have a new Android channel with our UUID
        android2 = Channel.objects.filter(deleted_on=None, channel_type="A").first()
        self.assertNotEqual(android2, android1)
        self.assertEqual(str(android2.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")

        # try to claim a bogus channel
        response = self.client.post(reverse("channels.types.android.claim"), dict(claim_code="Your Mom"))
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context["form"], "claim_code", "Invalid claim code, please check and try again.")

        # check our primary tel channel is the same as our outgoing
        default_sender = self.org.get_send_channel(URN.TEL_SCHEME)
        self.assertEqual(default_sender, android2)
        self.assertEqual(default_sender, self.org.get_receive_channel(URN.TEL_SCHEME))

        # re-register device with country as US
        reg_data = dict(
            cmds=[
                dict(cmd="fcm", fcm_id="FCM222", uuid="34c00a4c-e5b2-437e-9df5-9d20e3d80877"),
                dict(cmd="status", cc="US", dev="Nexus 5X"),
            ]
        )
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        self.assertEqual(response.status_code, 200)

        # channel country and device updated
        android2.refresh_from_db()
        self.assertEqual(android2.country, "US")
        self.assertEqual(android2.device, "Nexus 5X")
        self.assertEqual(android2.org, self.org)
        self.assertEqual(android2.config["FCM_ID"], "FCM222")
        self.assertEqual(str(android2.uuid), "34c00a4c-e5b2-437e-9df5-9d20e3d80877")
        self.assertIsNone(android2.deleted_on)

        # set back to RW...
        android2.country = "RW"
        android2.save(update_fields=("country",))

        # our country is RW
        self.assertEqual(self.org.default_country_code, "RW")

        self.assertEqual(self.org.default_country_code, "RW")

        # register another device with country as US
        reg_data = dict(
            cmds=[
                dict(cmd="fcm", fcm_id="FCM444", uuid="1f2b1d2a-9a41-4ee5-b09d-2f2b6a1d6d21"),
                dict(cmd="status", cc="US", dev="Nexus 6P"),
            ]
        )
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")

        claim_code = response.json()["cmds"][0]["relayer_claim_code"]

        # try to claim it...
        self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=claim_code, phone_number="12065551212")
        )

        # should work, can have two channels in different countries
        channel = Channel.objects.get(country="US")
        self.assertEqual(channel.address, "+12065551212")

        self.assertEqual(Channel.objects.filter(org=self.org, deleted_on=None).count(), 4)

        # normalize a URN with a fully qualified number
        normalized = URN.normalize_number("+12061112222", "")
        self.assertEqual("+12061112222", normalized)

        # not international format
        normalized = URN.normalize_number("0788383383", "")
        self.assertEqual("0788383383", normalized)

        # get our send channel without a URN, should just default to last
        default_channel = self.org.get_send_channel(URN.TEL_SCHEME)
        self.assertEqual(default_channel, channel)

        self.org = Org.objects.get(id=self.org.id)
        self.assertEqual("", self.org.default_country_code)

        # yet another registration in rwanda
        reg_data = dict(
            cmds=[
                dict(cmd="fcm", fcm_id="FCM555", uuid="6b6f77b6-53f5-46a9-bb92-fb1d5c623d63"),
                dict(cmd="status", cc="RW", dev="Nexus 5"),
            ]
        )
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        claim_code = response.json()["cmds"][0]["relayer_claim_code"]

        # try to claim it with number taken by other Android channel
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=claim_code, phone_number="+250788123124")
        )
        self.assertFormError(
            response.context["form"],
            "phone_number",
            "Another channel has this number. Please remove that channel first.",
        )

        # create channel in another org
        Channel.create(self.org2, self.admin2, "RW", "A", "", "+250788382382")

        # can claim it with this number, and because it's a fully qualified RW number, doesn't matter that channel is US
        response = self.client.post(
            reverse("channels.types.android.claim"), dict(claim_code=claim_code, phone_number="+250788382382")
        )
        self.assertRedirect(response, reverse("channels.channel_list"))

        # should be added with RW as the country
        self.assertTrue(Channel.objects.get(address="+250788382382", country="RW", org=self.org))

    def test_update(self):
        update_url = reverse("channels.channel_update", args=[self.channel.id])

        self.login(self.admin)
        response = self.client.get(update_url)
        self.assertEqual(
            ["name", "is_enabled", "allow_international", "loc"], list(response.context["form"].fields.keys())
        )

    def _register(self) -> Channel:
        reg_data = {
            "cmds": [
                {"cmd": "fcm", "fcm_id": "FCM111", "uuid": "34c00a4c-e5b2-437e-9df5-9d20e3d80877"},
                {"cmd": "status", "cc": "RW", "dev": "Nexus"},
            ]
        }
        response = self.client.post(reverse("register"), json.dumps(reg_data), content_type="application/json")
        return Channel.objects.get(id=response.json()["cmds"][0]["relayer_id"])

    @mock_mailroom
    def test_claim_syncs_after_commit(self, mr_mocks):
        # device was previously claimed by another workspace, and registering again doesn't take it out of there
        channel = self._register()
        channel.org = self.org2
        channel.save(update_fields=("org",))
        channel = self._register()
        self.assertEqual(self.org2, channel.org)

        self.login(self.admin)

        with override_settings(CELERY_TASK_ALWAYS_EAGER=False):
            with self.captureOnCommitCallbacks() as callbacks:
                response = self.client.post(
                    reverse("channels.types.android.claim"),
                    {"claim_code": channel.claim_code, "phone_number": "0788123124"},
                )

        self.assertRedirect(response, reverse("channels.channel_list"))

        channel.refresh_from_db()
        self.assertEqual(self.org, channel.org)

        # mailroom isn't called until the claim is committed
        self.assertEqual([], mr_mocks.calls["android_sync"])

        for callback in callbacks:
            callback()

        self.assertEqual([call(channel)], mr_mocks.calls["android_sync"])

    @mock_mailroom
    def test_claim_with_failed_sync(self, mr_mocks):
        channel = self._register()

        self.login(self.admin)

        mr_mocks.exception(
            mailroom.RequestException("android/sync", {}, MockResponse(400, '{"error": "no such android channel"}'))
        )

        with self.assertLogs("temba.channels.types.android.views", level="ERROR") as logs:
            response = self.client.post(
                reverse("channels.types.android.claim"),
                {"claim_code": channel.claim_code, "phone_number": "0788123124"},
            )

        self.assertIn("Unable to sync a claimed android channel: no such android channel", logs.output[0])

        # channel is still claimed
        self.assertRedirect(response, reverse("channels.channel_list"))

        channel.refresh_from_db()
        self.assertEqual(self.org, channel.org)
        self.assertEqual("+250788123124", channel.address)
        self.assertIsNone(channel.claim_code)
