from unittest.mock import patch

import requests

from django.urls import reverse

from temba.tests import MockResponse, TembaTest

from ...models import Channel
from .type import TelegramType


class TelegramTypeTest(TembaTest):
    def setUp(self):
        super().setUp()

        self.channel = self.create_channel(
            "TG",
            "Telegram",
            "12345",
            config={"auth_token": "123456789:BAEKbsOKAL23CXufXG4ksNV7Dq7e_1qi3j8"},
        )

    @patch("requests.post")
    @patch("requests.get")
    def test_claim(self, mock_get, mock_post):
        url = reverse("channels.types.telegram.claim")

        self.login(self.admin)

        # the new channel picker offers it
        self.assertChannelTypeOffered(url)

        # can fetch the claim page
        response = self.client.get(url)
        self.assertContains(response, "Connect Telegram")

        # claim with an invalid token
        mock_get.side_effect = [MockResponse(404, '{"ok": false, "error_code": 404,"description": "Not Found"}')]
        response = self.client.post(url, {"auth_token": "invalid"})
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "Your authentication token is invalid, please check and try again",
            response.context["form"].errors["auth_token"][0],
        )

        mock_get.side_effect = [
            MockResponse(
                200,
                '{"ok": true, "result": {"id": 123, "is_bot": true, "first_name": "Rapid", "last_name": "Bot", "username":"rapidbot"} }',
            ),
            MockResponse(
                200,
                '{"ok": true, "result": {"id": 123, "is_bot": true, "first_name": "Rapid", "last_name": "Bot", "username":"rapidbot"} }',
            ),
        ]
        mock_post.return_value = MockResponse(200, '{"ok": true, "result": "SUCCESS"}')

        response = self.client.post(url, {"auth_token": "184875172:BAEKbsOKAL23CXufXG4ksNV7Dq7e_1qi3j8"})
        channel = Channel.objects.get(address="rapidbot")
        self.assertEqual(channel.channel_type, "TG")
        self.assertEqual(
            channel.config,
            {
                "auth_token": "184875172:BAEKbsOKAL23CXufXG4ksNV7Dq7e_1qi3j8",
                "callback_domain": channel.callback_domain,
            },
        )

        self.assertRedirect(response, reverse("channels.channel_list"))
        self.assertEqual(302, response.status_code)

        response = self.client.post(url, {"auth_token": "184875172:BAEKbsOKAL23CXufXG4ksNV7Dq7e_1qi3j8"})
        self.assertEqual(
            "A telegram channel for this bot already exists on your account.",
            response.context["form"].errors["auth_token"][0],
        )

        # make sure we our telegram channel satisfies as a send channel
        send_channel = self.org.get_send_channel()
        self.assertIsNotNone(send_channel)
        self.assertEqual(send_channel.channel_type, "TG")

    @patch("requests.post")
    def test_soft_delete(self, mock_post):
        mock_post.return_value = MockResponse(200, '{"ok": true, "result": true}')

        self.channel.soft_delete(self.admin, interrupt=False)

        mock_post.assert_called_once_with(
            f"https://api.telegram.org/bot{self.channel.config['auth_token']}/deleteWebhook"
        )

    @patch("requests.post")
    def test_deactivate_errors(self, mock_post):
        token = self.channel.config["auth_token"]

        # a revoked token isn't a problem
        mock_post.return_value = MockResponse(401, '{"ok": false, "error_code": 401, "description": "Unauthorized"}')

        with self.assertNoLogs("temba.channels.models", level="ERROR"):
            self.channel.soft_delete(self.admin, interrupt=False)

        self.channel.refresh_from_db()
        self.assertIsNotNone(self.channel.deleted_on)

        # other errors are logged without the token
        for kwargs, expected in (
            ({"return_value": MockResponse(403, "{}")}, "HTTP 403"),
            ({"return_value": MockResponse(500, "{}")}, "HTTP 500"),
            (
                {"side_effect": requests.ConnectionError(f"failed with url: /bot{token}/deleteWebhook")},
                "ConnectionError",
            ),
        ):
            with self.subTest(expected):
                channel = self.create_channel("TG", "Telegram", "12345", config={"auth_token": token})
                mock_post.configure_mock(**{"side_effect": None, **kwargs})

                with self.assertLogs("temba.channels.models", level="ERROR") as logs:
                    channel.soft_delete(self.admin, interrupt=False)

                # output includes the traceback
                self.assertEqual(1, len(logs.output))
                self.assertIn(f"unable to delete Telegram webhook: {expected}", logs.output[0])
                self.assertNotIn(token, logs.output[0])

                channel.refresh_from_db()
                self.assertIsNotNone(channel.deleted_on)

    def test_get_error_ref_url(self):
        self.assertEqual("https://core.telegram.org/api/errors", TelegramType().get_error_ref_url(None, "420"))
