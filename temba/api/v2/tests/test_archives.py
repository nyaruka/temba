from datetime import datetime

from django.urls import reverse

from temba.archives.models import Archive
from temba.tests import matchers
from temba.utils.uuid import uuid7

from . import APITest


class ArchivesEndpointTest(APITest):
    def test_endpoint(self):
        endpoint_url = reverse("api.v2.archives") + ".json"

        self.assertGetNotPermitted(endpoint_url, [None, self.operator])
        self.assertPostNotAllowed(endpoint_url)
        self.assertDeleteNotAllowed(endpoint_url)

        # create some archives
        Archive.objects.create(
            uuid=uuid7(),
            org=self.org,
            start_date=datetime(2017, 4, 5),
            build_time=12,
            record_count=0,
            archive_type=Archive.TYPE_MSG,
            period=Archive.PERIOD_DAILY,
            location=None,
            hash=None,
            size=0,
        )
        archive2 = Archive.objects.create(
            uuid=uuid7(),
            org=self.org,
            start_date=datetime(2017, 5, 1),
            build_time=12,
            record_count=34,
            archive_type=Archive.TYPE_MSG,
            period=Archive.PERIOD_MONTHLY,
            location="temba-archives:orgs/1/messages/M2017-05-01.gz",
            hash="c81e728d9d4c2f636f067f89cc14862c",
            size=345,
        )
        archive3 = Archive.objects.create(
            uuid=uuid7(),
            org=self.org,
            start_date=datetime(2017, 6, 5),
            build_time=12,
            record_count=34,
            archive_type=Archive.TYPE_FLOWRUN,
            period=Archive.PERIOD_DAILY,
            location="temba-archives:orgs/1/messages/D2017-06-05.gz",
            hash="eccbc87e4b5ce2fe28308fd9f2a7baf3",
            size=345,
        )
        archive4 = Archive.objects.create(
            uuid=uuid7(),
            org=self.org,
            start_date=datetime(2017, 7, 1),
            build_time=12,
            record_count=34,
            archive_type=Archive.TYPE_FLOWRUN,
            period=Archive.PERIOD_MONTHLY,
            location="temba-archives:orgs/1/messages/D2017-07-05.gz",
            hash="a87ff679a2f3e71d9181a67b7542122c",
            size=345,
        )
        # this archive has been rolled up and it should not be included in the API responses
        Archive.objects.create(
            uuid=uuid7(),
            org=self.org,
            start_date=datetime(2017, 5, 1),
            build_time=12,
            record_count=34,
            size=345,
            hash="e4da3b7fbbce2345d7772b0674a318d5",
            archive_type=Archive.TYPE_FLOWRUN,
            period=Archive.PERIOD_DAILY,
            rollup=archive2,
        )

        # create archive for other org
        Archive.objects.create(
            uuid=uuid7(),
            org=self.org2,
            start_date=datetime(2017, 5, 1),
            build_time=12,
            record_count=34,
            size=345,
            hash="1679091c5a880faf6fb5e6087eb1b2dc",
            archive_type=Archive.TYPE_FLOWRUN,
            period=Archive.PERIOD_DAILY,
        )

        # there should be 4 archives in the response, because one has been rolled up
        self.assertGet(
            endpoint_url,
            [self.editor],
            results=[
                {
                    "type": "run",
                    "download_url": matchers.String(),
                    "hash": "a87ff679a2f3e71d9181a67b7542122c",
                    "period": "monthly",
                    "record_count": 34,
                    "size": 345,
                    "start_date": "2017-07-01",
                    "archive_type": "run",  # deprecated
                },
                {
                    "type": "run",
                    "download_url": matchers.String(),
                    "hash": "eccbc87e4b5ce2fe28308fd9f2a7baf3",
                    "period": "daily",
                    "record_count": 34,
                    "size": 345,
                    "start_date": "2017-06-05",
                    "archive_type": "run",
                },
                {
                    "type": "message",
                    "download_url": matchers.String(),
                    "hash": "c81e728d9d4c2f636f067f89cc14862c",
                    "period": "monthly",
                    "record_count": 34,
                    "size": 345,
                    "start_date": "2017-05-01",
                    "archive_type": "message",
                },
                {
                    "type": "message",
                    "download_url": None,
                    "hash": None,
                    "period": "daily",
                    "record_count": 0,
                    "size": 0,
                    "start_date": "2017-04-05",
                    "archive_type": "message",
                },
            ],
            num_queries=self.BASE_SESSION_QUERIES + 2,
        )

        self.assertGet(endpoint_url + "?after=2017-05-01", [self.editor], results=[archive4, archive3, archive2])
        self.assertGet(endpoint_url + "?after=2017-05-01&type=run", [self.editor], results=[archive4, archive3])

        # unknown archive type
        self.assertGet(endpoint_url + "?type=invalid", [self.editor], results=[])

        # only for dailies (using deprecated archive_type)
        self.assertGet(
            endpoint_url + "?after=2017-05-01&archive_type=run&period=daily", [self.editor], results=[archive3]
        )

        # only for monthlies
        self.assertGet(endpoint_url + "?period=monthly", [self.editor], results=[archive4, archive2])

        # test access from a user with no org
        self.login(self.non_org_user)
        response = self.client.get(endpoint_url)
        self.assertEqual(403, response.status_code)
