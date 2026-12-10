from uuid import UUID

from django.urls import Resolver404, resolve, reverse

from temba.tests import TembaTest


class UUIDObjectMixinTest(TembaTest):
    def test_url_pattern(self):
        read_url = reverse("channels.channel_read", args=[self.channel.uuid])
        self.assertEqual({"uuid": str(self.channel.uuid)}, resolve(read_url).kwargs)

        # anything that isn't a UUID doesn't match, so is a 404 rather than an invalid lookup
        for value in (
            "not-a-uuid",
            str(self.channel.uuid).upper(),
            UUID(str(self.channel.uuid)).hex,
            f"{{{self.channel.uuid}}}",
        ):
            with self.subTest(value=value):
                with self.assertRaises(Resolver404):
                    resolve(f"/channels/channel/read/{value}/")

        self.login(self.admin)
        self.assertEqual(200, self.client.get(read_url).status_code)
        self.assertEqual(404, self.client.get("/channels/channel/read/not-a-uuid/").status_code)
