from django.urls import reverse

from temba.tests import TembaTest

from ...models import Channel


class InfobipTypeTest(TembaTest):
    def test_claim(self):
        Channel.objects.all().delete()

        url = reverse("channels.types.infobip.claim")

        self.login(self.admin)

        # the new channel picker offers it
        self.assertChannelTypeOffered(url)

        # try to claim a channel
        response = self.client.get(url)
        post_data = response.context["form"].initial

        post_data["country"] = "NI"
        post_data["number"] = "250788123123"
        post_data["api_key"] = "12345"

        # reject anything that isn't a plain subdomain label
        post_data["subdomain"] = "https://xxxxx.api.infobip.com"
        response = self.client.post(url, post_data)
        self.assertFormError(response.context["form"], "subdomain", "Enter a valid subdomain.")

        post_data["subdomain"] = "abcde"
        response = self.client.post(url, post_data)

        channel = Channel.objects.get()

        self.assertEqual("NI", channel.country)
        self.assertEqual(post_data["api_key"], channel.config["api_key"])
        self.assertEqual("https://abcde.api.infobip.com", channel.config["base_url"])
        self.assertEqual(32, len(channel.config["secret"]))
        self.assertEqual("+250788123123", channel.address)
        self.assertEqual("IB", channel.channel_type)

        config_url = reverse("channels.channel_configuration", args=[channel.uuid])
        self.assertRedirect(response, config_url)

        response = self.client.get(config_url)
        self.assertEqual(200, response.status_code)

        # inbound messages and delivery reports both go to receive, and webhooks are signed with the secret
        self.assertContains(response, f"/c/ib/{channel.uuid}/receive")
        self.assertNotContains(response, f"/c/ib/{channel.uuid}/delivered")
        self.assertContains(response, channel.config["secret"])
        self.assertContains(response, "Sign delivery reports")

        # channels claimed before we signed webhooks don't have a secret to set up
        del channel.config["secret"]
        channel.save(update_fields=("config",))

        response = self.client.get(config_url)
        self.assertContains(response, f"/c/ib/{channel.uuid}/receive")
        self.assertNotContains(response, "Add a security setting")
        self.assertNotContains(response, "Sign delivery reports")

        Channel.objects.all().delete()

        response = self.client.get(url)
        post_data = response.context["form"].initial

        post_data["country"] = "NI"
        post_data["number"] = "20050"
        post_data["api_key"] = "12345"
        post_data["subdomain"] = "abcde"

        response = self.client.post(url, post_data)

        channel = Channel.objects.get()

        self.assertEqual("NI", channel.country)
        self.assertEqual(post_data["api_key"], channel.config["api_key"])
        self.assertEqual("https://abcde.api.infobip.com", channel.config["base_url"])
        self.assertEqual("20050", channel.address)
        self.assertEqual("IB", channel.channel_type)
