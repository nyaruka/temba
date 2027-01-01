from unittest.mock import patch

from twilio.base.exceptions import TwilioException, TwilioRestException
from twilio.http.response import Response

from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from temba.channels.models import Channel
from temba.contacts.models import URN
from temba.tests import TembaTest
from temba.tests.twilio import MockRequestValidator, MockTwilioClient

from .type import TwilioType


class TwilioTypeTest(TembaTest):
    @patch("temba.channels.types.twilio.views.TwilioClient", MockTwilioClient)
    @patch("temba.channels.types.twilio.type.TwilioClient", MockTwilioClient)
    @patch("twilio.request_validator.RequestValidator", MockRequestValidator)
    def test_claim(self):
        self.login(self.admin)

        claim_twilio = reverse("channels.types.twilio.claim")

        # remove any existing channels
        self.org.channels.update(deleted_on=timezone.now())

        # make sure twilio is on the claim page
        response = self.client.get(reverse("channels.channel_list"))
        self.assertContains(response, "Twilio")

        response = self.client.get(claim_twilio)
        self.assertEqual(response.status_code, 302)
        response = self.client.get(claim_twilio, follow=True)
        self.assertEqual(response.request["PATH_INFO"], reverse("channels.types.twilio.connect"))

        # check the connect view has no initial set
        response = self.client.get(reverse("channels.types.twilio.connect"))
        self.assertEqual(200, response.status_code)
        self.assertEqual(list(response.context["form"].fields.keys()), ["account_sid", "account_token", "loc"])
        self.assertFalse(response.context["form"].initial)

        # attach a Twilio account to the session
        session = self.client.session
        session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
        session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
        session.save()

        # hit the claim page, should now have a claim twilio link
        self.assertChannelTypeOffered(claim_twilio)

        response = self.client.get(claim_twilio)
        self.assertIn("account_trial", response.context)
        self.assertFalse(response.context["account_trial"])

        with patch("temba.channels.types.twilio.views.ClaimView.get_twilio_client") as mock_get_twilio_client:
            mock_get_twilio_client.return_value = None

            response = self.client.get(claim_twilio)
            self.assertRedirects(response, f"{reverse('channels.types.twilio.connect')}?claim_type=twilio")

            mock_get_twilio_client.side_effect = TwilioRestException(
                401, "http://twilio", msg="Authentication Failure", code=20003
            )

            response = self.client.get(claim_twilio)
            self.assertRedirects(
                response,
                f"{reverse('channels.types.twilio.connect')}?claim_type=twilio&reset_creds=reset&invalid_creds=1",
            )

            # which no longer has the credentials that failed
            self.assertNotIn(TwilioType.SESSION_ACCOUNT_SID, self.client.session)

            session = self.client.session
            session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
            session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
            session.save()

        with patch("temba.tests.twilio.MockTwilioClient.MockAccounts.get") as mock_get:
            mock_get.return_value = MockTwilioClient.MockAccount("Trial")

            response = self.client.get(claim_twilio)
            self.assertIn("account_trial", response.context)
            self.assertTrue(response.context["account_trial"])

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.list") as mock_search:
            search_url = reverse("channels.types.twilio.search")

            # try making empty request
            response = self.client.post(search_url, {})
            self.assertEqual(response.json(), [])

            # try searching for US number
            mock_search.return_value = [MockTwilioClient.MockPhoneNumber("+12062345678")]
            response = self.client.post(search_url, {"country": "US", "pattern": "206"})
            self.assertEqual(response.json(), ["+1 206-234-5678", "+1 206-234-5678", "+1 206-234-5678"])

            # try searching without area code
            response = self.client.post(search_url, {"country": "US", "pattern": ""})
            self.assertEqual(response.json(), ["+1 206-234-5678", "+1 206-234-5678", "+1 206-234-5678"])

            mock_search.return_value = []
            response = self.client.post(search_url, {"country": "US", "pattern": ""})
            self.assertEqual(
                response.json()["error"], "Sorry, no numbers found, please enter another area code and try again."
            )

            # try searching for non-US number
            mock_search.return_value = [MockTwilioClient.MockPhoneNumber("+442812345678")]
            response = self.client.post(search_url, {"country": "GB", "pattern": "028"})
            self.assertEqual(response.json(), ["+44 28 1234 5678", "+44 28 1234 5678", "+44 28 1234 5678"])

            mock_search.return_value = []
            response = self.client.post(search_url, {"country": "GB", "pattern": ""})
            self.assertEqual(
                response.json()["error"], "Sorry, no numbers found, please enter another pattern and try again."
            )

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.stream") as mock_numbers:
            mock_numbers.side_effect = lambda *args, **kwargs: iter([MockTwilioClient.MockPhoneNumber("+12062345678")])

            with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.stream") as mock_short_codes:
                mock_short_codes.side_effect = lambda *args, **kwargs: iter([])

                response = self.client.get(claim_twilio)
                self.assertContains(response, "206-234-5678")
                self.assertFalse(self.org.supports_ivr())

                # claim it
                response = self.client.post(claim_twilio, dict(country="US", phone_number="12062345678"))
                self.assertRedirects(response, reverse("channels.channel_list"))

                # make sure it is actually connected
                channel = Channel.objects.get(channel_type="T", org=self.org)
                self.assertEqual(
                    channel.role, Channel.ROLE_CALL + Channel.ROLE_ANSWER + Channel.ROLE_SEND + Channel.ROLE_RECEIVE
                )
                self.assertEqual(channel.tps, 1)
                self.assertTrue(channel.supports_ivr())
                self.assertTrue(self.org.supports_ivr())

                channel_config = channel.config
                self.assertEqual(channel_config[Channel.CONFIG_ACCOUNT_SID], "account-sid")
                self.assertEqual(channel_config[Channel.CONFIG_AUTH_TOKEN], "account-token")
                self.assertTrue(channel_config[Channel.CONFIG_APPLICATION_SID])
                self.assertTrue(channel_config[Channel.CONFIG_NUMBER_SID])

                # no more credential in the session
                self.assertNotIn(TwilioType.SESSION_ACCOUNT_SID, self.client.session)
                self.assertNotIn(TwilioType.SESSION_AUTH_TOKEN, self.client.session)

        response = self.client.get(reverse("channels.types.twilio.connect"))
        self.assertEqual(302, response.status_code)
        self.assertRedirects(response, reverse("channels.types.twilio.claim"))

        response = self.client.get(reverse("channels.types.twilio.connect") + "?claim_type=foo")
        self.assertEqual(302, response.status_code)
        self.assertRedirects(response, reverse("channels.channel_list"))

        response = self.client.get(reverse("channels.types.twilio.connect") + "?claim_type=twilio&reset_creds=reset")
        self.assertEqual(200, response.status_code)

        session = self.client.session
        session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
        session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
        session.save()

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.stream") as mock_numbers:
            mock_numbers.side_effect = lambda *args, **kwargs: iter([MockTwilioClient.MockPhoneNumber("+12062345678")])

            with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.stream") as mock_short_codes:
                mock_short_codes.side_effect = lambda *args, **kwargs: iter([])

                response = self.client.get(claim_twilio)
                self.assertContains(response, "206-234-5678")

                # claim it
                response = self.client.post(claim_twilio, dict(country="US", phone_number="12062345678"))
                self.assertFormError(
                    response.context["form"], None, "This channel is already connected in this workspace."
                )

                # make sure the schemes do not overlap, having a WhatsApp channel with the same number
                channel = Channel.objects.get(channel_type="T", org=self.org)
                channel.channel_type = "WAC"
                channel.schemes = [URN.WHATSAPP_SCHEME]
                channel.save(
                    update_fields=(
                        "channel_type",
                        "schemes",
                    )
                )

                # now we can clain the number already used for Twilio WhatsApp
                response = self.client.post(claim_twilio, dict(country="US", phone_number="12062345678"))
                self.assertRedirects(response, reverse("channels.channel_list"))

                # make sure it is actually connected
                channel = Channel.objects.get(channel_type="T", org=self.org)
                self.assertEqual(
                    channel.role, Channel.ROLE_CALL + Channel.ROLE_ANSWER + Channel.ROLE_SEND + Channel.ROLE_RECEIVE
                )
                self.assertEqual(channel.tps, 1)

                channel_config = channel.config
                self.assertEqual(channel_config[Channel.CONFIG_ACCOUNT_SID], "account-sid")
                self.assertEqual(channel_config[Channel.CONFIG_AUTH_TOKEN], "account-token")
                self.assertTrue(channel_config[Channel.CONFIG_APPLICATION_SID])
                self.assertTrue(channel_config[Channel.CONFIG_NUMBER_SID])

        session = self.client.session
        session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
        session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
        session.save()

        # voice only number
        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.stream") as mock_numbers:
            mock_numbers.side_effect = lambda *args, **kwargs: iter(
                [MockTwilioClient.MockPhoneNumber("+554139087835", sms=False, voice=True)]
            )

            with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.stream") as mock_short_codes:
                mock_short_codes.side_effect = lambda *args, **kwargs: iter([])
                Channel.objects.all().delete()

                with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.get") as mock_numbers_get:
                    mock_numbers_get.return_value = MockTwilioClient.MockPhoneNumber(
                        "+554139087835", sms=False, voice=True
                    )

                    response = self.client.get(claim_twilio)
                    self.assertContains(response, "+55 41 3908-7835")

                    # claim it
                    mock_numbers.side_effect = lambda *args, **kwargs: iter(
                        [MockTwilioClient.MockPhoneNumber("+554139087835", sms=False, voice=True)]
                    )
                    response = self.client.post(claim_twilio, dict(country="BR", phone_number="554139087835"))
                    self.assertRedirects(response, reverse("channels.channel_list"))

                    # make sure it is actually connected
                    channel = Channel.objects.get(channel_type="T", org=self.org)
                    self.assertEqual(channel.role, Channel.ROLE_CALL + Channel.ROLE_ANSWER)
                    self.assertEqual(channel.tps, 10)

        session = self.client.session
        session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
        session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
        session.save()

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.stream") as mock_numbers:
            mock_numbers.side_effect = lambda *args, **kwargs: iter([MockTwilioClient.MockPhoneNumber("+4545335500")])

            with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.stream") as mock_short_codes:
                mock_short_codes.side_effect = lambda *args, **kwargs: iter([])

                Channel.objects.all().delete()

                response = self.client.get(claim_twilio)
                self.assertContains(response, "45 33 55 00")
                self.assertEqual(mock_numbers.call_args_list[0][1], {"page_size": 1000})

                # claim it
                response = self.client.post(claim_twilio, dict(country="DK", phone_number="4545335500"))
                self.assertRedirects(response, reverse("channels.channel_list"))

                # make sure it is actually connected
                channel = Channel.objects.get(channel_type="T", org=self.org)
                self.assertEqual(channel.tps, 10)

        session = self.client.session
        session[TwilioType.SESSION_ACCOUNT_SID] = "account-sid"
        session[TwilioType.SESSION_AUTH_TOKEN] = "account-token"
        session.save()

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.stream") as mock_numbers:
            mock_numbers.side_effect = lambda *args, **kwargs: iter([])

            with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.stream") as mock_short_codes:
                mock_short_codes.side_effect = lambda *args, **kwargs: iter([MockTwilioClient.MockShortCode("8080")])

                with patch("temba.tests.twilio.MockTwilioClient.MockShortCodes.get") as mock_short_codes_get:
                    mock_short_codes_get.return_value = MockTwilioClient.MockShortCode("8080")

                    Channel.objects.all().delete()

                    self.org.timezone = "America/New_York"
                    self.org.save(update_fields=("timezone",))

                    response = self.client.get(claim_twilio)
                    self.assertContains(response, "8080")
                    self.assertContains(response, 'class="country">US')  # we look up the country from the timezone

                    # claim it
                    mock_short_codes.side_effect = lambda *args, **kwargs: iter(
                        [MockTwilioClient.MockShortCode("8080")]
                    )
                    response = self.client.post(claim_twilio, dict(country="US", phone_number="8080"))
                    self.assertRedirects(response, reverse("channels.channel_list"))
                    self.assertEqual(mock_numbers.call_args_list[0][1], {"page_size": 1000})

                    # make sure it is actually connected
                    channel = Channel.objects.get(channel_type="T", org=self.org)
                    self.assertEqual(channel.tps, 100)

        twilio_channel = self.org.channels.get(channel_type="T", deleted_on=None)
        # make channel support both sms and voice to check we clear both applications
        twilio_channel.role = Channel.ROLE_SEND + Channel.ROLE_RECEIVE + Channel.ROLE_ANSWER + Channel.ROLE_CALL
        twilio_channel.config["application_sid"] = "TwilioTestSid"
        twilio_channel.save(update_fields=("role", "config"))
        self.assertEqual("T", twilio_channel.channel_type)

        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumber.update") as mock_numbers:
            # our twilio channel removal fails on arbitrary twilio errors
            mock_numbers.side_effect = TwilioRestException(400, "http://twilio", msg="Twilio Error", code=123)
            self.client.post(reverse("channels.channel_delete", args=[twilio_channel.uuid]))
            twilio_channel.refresh_from_db()
            self.assertIsNone(twilio_channel.deleted_on)

            # but not on bad auth, as that means our key is no longer valid
            mock_numbers.side_effect = TwilioRestException(
                401, "http://twilio", msg="Authentication Failure", code=20003
            )
            self.client.post(reverse("channels.channel_delete", args=[twilio_channel.uuid]))
            twilio_channel.refresh_from_db()
            self.assertIsNotNone(twilio_channel.deleted_on)

            twilio_channel.deleted_on = None
            twilio_channel.save(update_fields=("deleted_on",))

            # now lets be successful
            mock_numbers.side_effect = None
            self.client.post(reverse("channels.channel_delete", args=[twilio_channel.uuid]))
            self.assertIsNone(self.org.channels.filter(deleted_on=None).first())
            self.assertEqual(mock_numbers.call_args_list[-1][1], dict(voice_application_sid="", sms_application_sid=""))

            # deleting a channel other than by the user removing it, e.g. with its workspace, logs Twilio errors instead
            twilio_channel.deleted_on = None
            twilio_channel.save(update_fields=("deleted_on",))
            mock_numbers.side_effect = TwilioRestException(400, "http://twilio", msg="Twilio Error", code=123)

            with self.assertLogs("temba.channels.models", level="ERROR"):
                twilio_channel.soft_delete(self.admin)

            twilio_channel.refresh_from_db()
            self.assertIsNotNone(twilio_channel.deleted_on)

    @patch("temba.channels.types.twilio.views.TwilioClient", MockTwilioClient)
    @patch("temba.channels.types.twilio.type.TwilioClient", MockTwilioClient)
    @patch("twilio.request_validator.RequestValidator", MockRequestValidator)
    def test_update(self):
        config = {
            Channel.CONFIG_ACCOUNT_SID: "TEST_SID",
            Channel.CONFIG_AUTH_TOKEN: "TEST_TOKEN",
        }
        twilio_channel = self.org.channels.all().first()
        twilio_channel.config = config
        twilio_channel.channel_type = "T"
        twilio_channel.save(
            update_fields=(
                "config",
                "channel_type",
            )
        )

        update_url = reverse("channels.channel_update", args=[twilio_channel.id])

        self.login(self.admin)
        response = self.client.get(update_url)
        self.assertEqual(
            ["name", "is_enabled", "allow_international", "account_sid", "auth_token", "loc"],
            list(response.context["form"].fields.keys()),
        )

        post_data = dict(name="Foo channel", allow_international=False, account_sid="ACC_SID", auth_token="ACC_Token")

        response = self.client.post(update_url, post_data)

        self.assertEqual(response.status_code, 302)

        twilio_channel.refresh_from_db()
        self.assertEqual(twilio_channel.name, "Foo channel")
        # we used the primary credentials returned on the account fetch even though we submit the others
        self.assertEqual(twilio_channel.config[Channel.CONFIG_ACCOUNT_SID], "AccountSid")
        self.assertEqual(twilio_channel.config[Channel.CONFIG_AUTH_TOKEN], "AccountToken")
        self.assertTrue(twilio_channel.check_credentials())

        # credentials aren't checked if config is unchanged
        with patch("temba.channels.types.twilio.type.TwilioType.check_credentials") as mock_check_credentials:
            mock_check_credentials.return_value = False

            response = self.client.post(update_url, post_data | {"name": "Bar channel"})
            self.assertEqual(response.status_code, 302)
            mock_check_credentials.assert_not_called()

            response = self.client.post(update_url, post_data | {"allow_international": True})
            self.assertFormError(response.context["form"], None, "Credentials don't appear to be valid.")

        # staff users see extra fields
        self.login(self.customer_support, choose_org=self.org)
        response = self.client.get(update_url)
        self.assertEqual(
            ["name", "is_enabled", "allow_international", "tps", "account_sid", "auth_token", "loc"],
            list(response.context["form"].fields.keys()),
        )

    @patch("temba.channels.types.twilio.type.TwilioClient", MockTwilioClient)
    @patch("twilio.request_validator.RequestValidator", MockRequestValidator)
    def test_deactivate(self):
        # make our channel of the twilio ilk
        config = {
            Channel.CONFIG_ACCOUNT_SID: "TEST_SID",
            Channel.CONFIG_AUTH_TOKEN: "TEST_TOKEN",
        }
        twilio_channel = self.org.channels.all().first()
        twilio_channel.config = config
        twilio_channel.channel_type = "T"
        twilio_channel.save(
            update_fields=(
                "config",
                "channel_type",
            )
        )

        # mock an authentication failure while deleting
        with patch("temba.tests.twilio.MockTwilioClient.MockPhoneNumbers.update") as mock_numbers:
            mock_numbers.side_effect = TwilioRestException(
                401, "http://twilio", msg="Authentication Failure", code=20003
            )

            # deleting shouldn't blow up on auth failures
            twilio_channel.soft_delete(self.admin, interrupt=False)
            twilio_channel.refresh_from_db()
            self.assertIsNotNone(twilio_channel.deleted_on)

    @patch("temba.channels.types.twilio.type.TwilioClient", MockTwilioClient)
    def test_deactivate_errors(self):
        def create_channel(**config):
            return self.create_channel(
                "T", "Twilio", "+12065550100", config={"account_sid": "TEST_SID", "auth_token": "TEST_TOKEN", **config}
            )

        def page_error(status, body):
            return TwilioException("Unable to fetch page", Response(status, body))

        phone_numbers = "temba.tests.twilio.MockTwilioClient.MockPhoneNumbers"
        auth_error = TwilioRestException(401, "http://twilio", msg="Authentication Failure", code=20003)
        auth_page_error = page_error(401, '{"code": 20003, "message": "authentication failed", "status": 401}')

        # if updating the number fails to authenticate, we don't try to look it up
        channel = create_channel(number_sid="PN123")
        with patch(f"{phone_numbers}.get", side_effect=auth_error), patch(f"{phone_numbers}.stream") as mock_stream:
            with self.assertNoLogs("temba.channels.models", level="ERROR"):
                channel.soft_delete(self.admin, interrupt=False)

        mock_stream.assert_not_called()
        channel.refresh_from_db()
        self.assertIsNotNone(channel.deleted_on)

        # without a number SID the lookup is the first thing to fail
        channel = create_channel()
        with patch(f"{phone_numbers}.stream", side_effect=auth_page_error):
            with self.assertNoLogs("temba.channels.models", level="ERROR"):
                channel.soft_delete(self.admin, interrupt=False)

        channel.refresh_from_db()
        self.assertIsNotNone(channel.deleted_on)

        # any other failure of the lookup is logged
        for error in (
            page_error(403, '{"code": 20403, "message": "forbidden", "status": 403}'),
            page_error(502, "<html>Bad Gateway</html>"),
            TwilioException("Page Records can not be deserialized"),
        ):
            with self.subTest(str(error)):
                channel = create_channel()
                with patch(f"{phone_numbers}.stream", side_effect=error):
                    with self.assertLogs("temba.channels.models", level="ERROR"):
                        channel.soft_delete(self.admin, interrupt=False)

                channel.refresh_from_db()
                self.assertIsNotNone(channel.deleted_on)

        # unless a user is removing the channel, in which case they're told and the channel is kept
        self.login(self.admin)

        for error, message in (
            (
                TwilioRestException(500, "http://twilio", msg="Server Error", code=20500),
                "Twilio reported an error removing your channel (error code 20500). Please try again later.",
            ),
            (
                page_error(502, "<html>Bad Gateway</html>"),
                "Twilio reported an error removing your channel. Please try again later.",
            ),
        ):
            with self.subTest(message):
                channel = create_channel()
                with patch(f"{phone_numbers}.stream", side_effect=error):
                    response = self.client.post(reverse("channels.channel_delete", args=[channel.uuid]))

                self.assertEqual(message, [str(m) for m in get_messages(response.wsgi_request)][-1])

                channel.refresh_from_db()
                self.assertIsNone(channel.deleted_on)

    def test_get_error_ref_url(self):
        self.assertEqual("https://www.twilio.com/docs/api/errors/30006", TwilioType().get_error_ref_url(None, "30006"))

    @patch("temba.channels.types.twilio.type.TwilioClient", MockTwilioClient)
    @patch("twilio.request_validator.RequestValidator", MockRequestValidator)
    def test_check_credentials(self):
        self.assertTrue(TwilioType().check_credentials({"account_sid": "AccountSid", "auth_token": "AccountToken"}))

        with patch("temba.tests.twilio.MockTwilioClient.MockAccount.fetch") as mock_fetch:
            mock_fetch.side_effect = Exception("blah!")
            self.assertFalse(
                TwilioType().check_credentials({"account_sid": "AccountSid", "auth_token": "AccountToken"})
            )

    @patch("temba.channels.types.twilio.views.TwilioClient", MockTwilioClient)
    @patch("twilio.request_validator.RequestValidator", MockRequestValidator)
    def test_twilio_connect(self):
        with patch("temba.tests.twilio.MockTwilioClient.MockAccounts.get") as mock_get:
            mock_get.return_value = MockTwilioClient.MockAccount("Full")

            connect_url = reverse("channels.types.twilio.connect")

            self.login(self.admin)

            response = self.client.get(connect_url)
            self.assertEqual(200, response.status_code)
            self.assertEqual(list(response.context["form"].fields.keys()), ["account_sid", "account_token", "loc"])
            self.assertFalse(response.context["form"].initial)

            # try posting without an account token
            post_data = {"account_sid": "AccountSid"}
            response = self.client.post(connect_url, post_data)
            self.assertFormError(response.context["form"], "account_token", "This field is required.")

            # now add the account token and try again
            post_data["account_token"] = "AccountToken"

            # but with an unexpected exception
            with patch("temba.tests.twilio.MockTwilioClient.__init__") as mock:
                mock.side_effect = Exception("Unexpected")
                response = self.client.post(connect_url, post_data)
                self.assertEqual(
                    response.context["errors"][0],
                    "The Twilio account SID and Token seem invalid. Please check them again and retry.",
                )

            response = self.client.post(connect_url, post_data)

            self.assertIn(TwilioType.SESSION_ACCOUNT_SID, self.client.session)
            self.assertIn(TwilioType.SESSION_AUTH_TOKEN, self.client.session)
            self.assertEqual(self.client.session[TwilioType.SESSION_ACCOUNT_SID], "AccountSid")
            self.assertEqual(self.client.session[TwilioType.SESSION_AUTH_TOKEN], "AccountToken")

            # when the user submit the secondary token, we use it to get the primary one from the rest API
            with patch("temba.tests.twilio.MockTwilioClient.MockAccounts.get") as mock_get_primary:
                with patch("twilio.rest.api.v2010.account.AccountContext.fetch") as mock_account_fetch:
                    mock_get_primary.return_value = MockTwilioClient.MockAccount("Full", "PrimaryAccountToken")
                    mock_account_fetch.return_value = MockTwilioClient.MockAccount("Full", "PrimaryAccountToken")

                    response = self.client.post(connect_url, post_data)
                    self.assertEqual(response.status_code, 302)

                    response = self.client.post(connect_url, post_data, follow=True)
                    self.assertEqual(response.request["PATH_INFO"], reverse("channels.types.twilio.claim"))

                    self.assertIn(TwilioType.SESSION_ACCOUNT_SID, self.client.session)
                    self.assertIn(TwilioType.SESSION_AUTH_TOKEN, self.client.session)
                    self.assertEqual(self.client.session[TwilioType.SESSION_ACCOUNT_SID], "AccountSid")
                    self.assertEqual(self.client.session[TwilioType.SESSION_AUTH_TOKEN], "PrimaryAccountToken")

                    response = self.client.post(
                        f"{reverse('channels.types.twilio.connect')}?claim_type=twilio", post_data, follow=True
                    )
                    self.assertEqual(response.request["PATH_INFO"], reverse("channels.types.twilio.claim"))

                    response = self.client.post(
                        f"{reverse('channels.types.twilio.connect')}?claim_type=twilio_messaging_service",
                        post_data,
                        follow=True,
                    )
                    self.assertEqual(
                        response.request["PATH_INFO"], reverse("channels.types.twilio_messaging_service.claim")
                    )

                    response = self.client.post(
                        f"{reverse('channels.types.twilio.connect')}?claim_type=twilio_whatsapp",
                        post_data,
                        follow=True,
                    )
                    self.assertEqual(response.request["PATH_INFO"], reverse("channels.types.twilio_whatsapp.claim"))

                    response = self.client.post(
                        f"{reverse('channels.types.twilio.connect')}?claim_type=unknown", post_data, follow=True
                    )
                    self.assertEqual(response.request["PATH_INFO"], reverse("channels.channel_list"))
