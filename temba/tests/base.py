import copy
import os
from datetime import date, datetime, timedelta
from functools import wraps
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import iso8601
from allauth.account.models import EmailAddress
from django_valkey import get_valkey_connection
from PIL import Image, ImageDraw
from smartmin.tests import SmartminTest

from django.conf import settings
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from temba.archives.models import Archive, jsonlgz_encode
from temba.channels.models import Channel, ChannelEvent, ChannelLog
from temba.contacts.models import URN, Contact, ContactField, ContactGroup, ContactImport
from temba.flows.models import Flow, FlowRun, FlowSession, FlowStart
from temba.ivr.models import Call
from temba.knowledge.models import HelpSite
from temba.locations.models import AdminBoundary, BoundaryAlias
from temba.mailroom.events import Event
from temba.msgs.models import Broadcast, Label, Msg
from temba.orgs.models import Org, OrgRole
from temba.templates.models import Template
from temba.tickets.models import Ticket
from temba.users.models import User
from temba.utils import dynamo, json, s3 as s3_utils
from temba.utils.uuid import UUID, uuid4, uuid7

from .dynamo import dynamo_truncate
from .mailroom import (
    Mocks,
    contact_urn_lookup,
    create_broadcast,
    create_contact_locally,
    create_flowstart,
    derive_msg_folder,
    resolve_destination,
    set_mocks,
    update_field_locally,
)


class TembaTest(SmartminTest):
    """
    Base class for our unit tests
    """

    databases = ("default", "readonly")
    default_password = "Qwerty123"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.superuser = User.objects.create_user("super@user.com", cls.default_password, is_superuser=True)

        # create different user types
        cls.non_org_user = cls.create_user("nonorg@textit.com")
        cls.admin = cls.create_user("admin@textit.com", first_name="Andy")
        cls.editor = cls.create_user("editor@textit.com", first_name="Ed", last_name="McEdits")
        cls.operator = cls.create_user("operator@textit.com", first_name="Agnes")
        cls.customer_support = cls.create_user("support@textit.com", is_staff=True)

        # mark all of their emails as verified
        for user in User.objects.all():
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

        cls.org = Org.objects.create(
            name="Nyaruka",
            timezone=ZoneInfo("Africa/Kigali"),
            flow_languages=["eng", "kin"],
            created_by=cls.admin,
            modified_by=cls.admin,
        )
        cls.org.initialize()
        cls.org.add_user(cls.admin, OrgRole.ADMINISTRATOR)
        cls.org.add_user(cls.editor, OrgRole.EDITOR)
        cls.org.add_user(cls.operator, OrgRole.OPERATOR)

        # setup a second org with a single admin
        cls.admin2 = cls.create_user("administrator@trileet.com")
        EmailAddress.objects.create(user=cls.admin2, email=cls.admin2.email, verified=True, primary=True)
        cls.org2 = Org.objects.create(
            name="Trileet Inc.",
            timezone=ZoneInfo("US/Pacific"),
            flow_languages=["eng"],
            created_by=cls.admin2,
            modified_by=cls.admin2,
        )
        cls.org2.initialize()
        cls.org2.add_user(cls.admin2, OrgRole.ADMINISTRATOR)

        # a single Android channel
        cls.channel = Channel.create(
            cls.org,
            cls.admin,
            "RW",
            "A",
            name="Test Channel",
            address="+250785551212",
            device="Nexus 5X",
            secret="12345",
            config={Channel.CONFIG_FCM_ID: "123"},
        )

    def setUp(self):
        super().setUp()

        # every test gets a mocked mailroom client (see temba.mailroom.get_client) using these mocks, which tests
        # can access as mr_mocks by decorating themselves with @mock_mailroom
        self.mr_mocks = Mocks()
        set_mocks(self.mr_mocks)
        self.addCleanup(set_mocks, None)

        # OrgRole.group and OrgRole.permissions are cached properties so get those cached before test starts to avoid
        # query count differences when a test is first to request it and when it's not.
        for role in OrgRole:
            role.group  # noqa
            role.permissions  # noqa

        # likewise the help site domains that every request is checked against are cached, so warm that cache
        HelpSite.get_domains()

        self.maxDiff = None

    def setUpLocations(self):
        """
        Installs some basic test location data for Rwanda
        """
        self.country = AdminBoundary.create(osm_id="171496", name="Rwanda", level=0)
        self.state1 = AdminBoundary.create(osm_id="1708283", name="Kigali City", level=1, parent=self.country)
        self.state2 = AdminBoundary.create(osm_id="171591", name="Eastern Province", level=1, parent=self.country)
        self.district1 = AdminBoundary.create(osm_id="R1711131", name="Gatsibo", level=2, parent=self.state2)
        self.district2 = AdminBoundary.create(osm_id="1711163", name="Kayônza", level=2, parent=self.state2)
        self.district3 = AdminBoundary.create(osm_id="3963734", name="Nyarugenge", level=2, parent=self.state1)
        self.district4 = AdminBoundary.create(osm_id="1711142", name="Rwamagana", level=2, parent=self.state2)
        self.ward1 = AdminBoundary.create(osm_id="171113181", name="Kageyo", level=3, parent=self.district1)
        self.ward2 = AdminBoundary.create(osm_id="171116381", name="Kabare", level=3, parent=self.district2)
        self.ward3 = AdminBoundary.create(osm_id="VMN.49.1_1", name="Bukure", level=3, parent=self.district4)

        BoundaryAlias.create(self.org, self.admin, self.state1, "Kigari")
        BoundaryAlias.create(self.org2, self.admin2, self.state1, "Chigali")

        self.country.update_path()

        self.org.root_location = self.country
        self.org.save(update_fields=("root_location",))

    def login(self, user, *, choose_org=None):
        self.assertTrue(
            self.client.login(username=user.email, password=self.default_password),
            f"couldn't login as {user.email}:{self.default_password}",
        )

        # infer our org if we weren't handed one
        if not choose_org:
            choose_org = user.orgs.filter(deleted_on=None).order_by("-created_on").first()

        if choose_org:
            session = self.client.session
            session.update({"org_id": choose_org.id})
            session.save()

    def login_with_sso(self, user, *, choose_org=None):
        """
        Logs in the given user with a session that records them as having logged in with SSO
        """
        self.login(user, choose_org=choose_org)

        session = self.client.session
        session["account_authentication_methods"] = [{"method": "socialaccount", "at": 0, "provider": "google"}]
        session["account_authentication_methods_user"] = str(user.pk)
        session.save()

    def load_json(self, path: str, substitutions=None) -> dict:
        """
        Loads a JSON test file from a path relative to the test data directory
        """

        with open(os.path.join(settings.TESTDATA_DIR, path), "r") as f:
            data = f.read()

            if substitutions:
                for k, v in substitutions.items():
                    data = data.replace(k, str(v))

            return json.loads(data)

    def import_file(self, path: str, substitutions=None):
        """
        Imports definitions from a JSON file
        """

        self.org.import_app(self.load_json(path, substitutions), self.admin, site="http://rapidpro.io")

    def get_flow(self, filename, substitutions=None, name=None):
        now = timezone.now()

        self.import_file(f"flows/{filename}.json", substitutions=substitutions)

        imported_flows = Flow.objects.filter(org=self.org, saved_on__gt=now)
        flow = imported_flows.filter(name=name).first() if name else imported_flows.order_by("id").last()

        assert flow, f"no flow imported from {filename}.json"

        flow.org = self.org
        return flow

    @classmethod
    def create_admin_group(cls, name: str, orgs=(), users=()) -> Group:
        """
        Creates an auth group which is an admin group of the given orgs, with the given users as members
        """
        group = Group.objects.create(name=name)
        for org in orgs:
            org.admin_groups.add(group)
        for user in users:
            user.groups.add(group)
        return group

    @classmethod
    def create_user(cls, email, group_names=(), **kwargs):
        user = User.objects.create_user(email=email, password=cls.default_password, **kwargs)

        for group in group_names:
            user.groups.add(Group.objects.get(name=group))
        return user

    def create_contact(
        self,
        name=None,
        *,
        language=None,
        phone=None,
        urns=None,
        fields=None,
        org=None,
        user=None,
        status=Contact.STATUS_ACTIVE,
        **kwargs,
    ):
        """
        Create a new contact
        """

        org = org or self.org
        user = user or self.admin
        urns = [URN.from_tel(phone)] if phone else urns

        return create_contact_locally(
            org,
            user,
            name,
            language,
            urns or [],
            fields or {},
            group_uuids=[],
            status=status,
            **kwargs,
        )

    def create_group(self, name, contacts=(), query=None, org=None):
        assert not (contacts and query), "can't provide contact list for a smart group"

        if query:
            return ContactGroup.create_smart(org or self.org, self.admin, name, query=query)
        else:
            group = ContactGroup.create_manual(org or self.org, self.admin, name)
            if contacts:
                group.contacts.add(*contacts)
            return group

    def create_label(self, name, *, org=None):
        return Label.create(org or self.org, self.admin, name)

    def add_msg_label(self, msg, label):
        """
        Labels a message directly, bypassing the checks mailroom makes on what can be labelled. Tests of labelling
        itself should go through the mailroom mock instead.
        """
        msg.labels.add(label, through_defaults={"msg_uuid": msg.uuid})

    def create_field(
        self,
        key,
        name,
        value_type=ContactField.TYPE_TEXT,
        priority=0,
        show_in_table=False,
        operator_access=ContactField.ACCESS_VIEW,
        org=None,
    ):
        org = org or self.org

        assert not org.fields.filter(key=key, deleted_on=None).exists(), f"field with key {key} already exists"

        return ContactField.objects.create(
            org=org,
            key=key,
            name=name,
            is_system=False,
            value_type=value_type,
            priority=priority,
            show_in_table=show_in_table,
            operator_access=operator_access,
            created_by=self.admin,
            modified_by=self.admin,
        )

    def create_incoming_msg(
        self,
        contact,
        text,
        channel=None,
        attachments=(),
        status=Msg.STATUS_HANDLED,
        visibility=Msg.VISIBILITY_VISIBLE,
        archived=False,
        created_on=None,
        external_identifier=None,
        voice=False,
        flow=None,
        logs=None,
    ):
        msg = self._create_msg(
            contact,
            text,
            Msg.DIRECTION_IN,
            channel=channel,
            msg_type=Msg.TYPE_VOICE if voice else Msg.TYPE_TEXT,
            attachments=attachments,
            quick_replies=None,
            status=status,
            created_on=created_on,
            visibility=visibility,
            external_identifier=external_identifier,
            flow=flow,
            logs=logs,
        )

        # archived isn't a state a message is created in - it's a folder a handled visible message is moved to
        if archived:
            assert msg.folder in (Msg.FOLDER_INBOX, Msg.FOLDER_HANDLED), (
                "only inbox or handled messages can be archived"
            )

            msg.folder = Msg.FOLDER_ARCHIVED
            msg.save(update_fields=("folder",))

        return msg

    def create_incoming_msgs(self, contact, count):
        for m in range(count):
            self.create_incoming_msg(contact, f"Test {m}")

    def create_outgoing_msg(
        self,
        contact,
        text,
        channel=None,
        attachments=(),
        quick_replies=(),
        status=Msg.STATUS_SENT,
        created_on=None,
        created_by=None,
        sent_on=None,
        high_priority=False,
        voice=False,
        next_attempt=None,
        failed_reason=None,
        flow=None,
        logs=None,
    ):
        if failed_reason:
            status = Msg.STATUS_FAILED

        if status in (Msg.STATUS_WIRED, Msg.STATUS_SENT, Msg.STATUS_DELIVERED) and not sent_on:
            sent_on = timezone.now()

        return self._create_msg(
            contact,
            text,
            Msg.DIRECTION_OUT,
            channel=channel,
            msg_type=Msg.TYPE_VOICE if voice else Msg.TYPE_TEXT,
            attachments=attachments,
            quick_replies=quick_replies,
            status=status,
            created_on=created_on,
            created_by=created_by,
            sent_on=sent_on,
            high_priority=high_priority,
            flow=flow,
            next_attempt=next_attempt,
            failed_reason=failed_reason,
            logs=logs,
        )

    def _create_msg(
        self,
        contact,
        text,
        direction,
        *,
        channel,
        msg_type,
        attachments,
        quick_replies,
        status,
        created_on,
        created_by=None,
        sent_on=None,
        visibility=Msg.VISIBILITY_VISIBLE,
        external_identifier=None,
        high_priority=False,
        flow=None,
        broadcast=None,
        locale=None,
        next_attempt=None,
        failed_reason=None,
        logs=None,
    ):
        assert not channel or channel.org == contact.org, "channel belong to different org than contact"

        org = contact.org
        created_on = created_on or timezone.now()  # uuid is derived from it, so read the clock once

        if failed_reason == Msg.FAILED_NO_DESTINATION:
            channel = None
            contact_urn = None
        else:
            channel, contact_urn = resolve_destination(org, contact, channel)

            assert channel and contact_urn, "messages require a channel and contact URN, except for failed_reason=D"

        msg = Msg(
            uuid=uuid7(created_on),
            org=org,
            direction=direction,
            contact=contact,
            contact_urn=contact_urn,
            text=text,
            attachments=attachments,
            quickreplies=quick_replies,
            locale=locale,
            channel=channel,
            status=status or (Msg.STATUS_PENDING if direction == Msg.DIRECTION_IN else Msg.STATUS_INITIALIZING),
            msg_type=msg_type,
            visibility=visibility,
            is_android=bool(channel and channel.is_android),
            external_identifier=external_identifier,
            high_priority=high_priority,
            created_on=created_on,
            created_by=created_by,
            modified_on=timezone.now(),
            sent_on=sent_on,
            broadcast=broadcast,
            flow=flow,
            next_attempt=next_attempt,
            failed_reason=failed_reason,
            log_uuids=[l.uuid for l in logs or []],
        )

        # mailroom and courier write the folder when they write the message
        msg.folder = derive_msg_folder(msg)
        msg.save()

        return msg

    def create_broadcast(
        self,
        user,
        translations: dict[str, dict],
        groups=(),
        contacts=(),
        urns=(),
        exclude=None,
        status=Broadcast.STATUS_COMPLETED,
        msg_status=Msg.STATUS_SENT,
        parent=None,
        schedule=None,
        created_on=None,
        org=None,
    ):
        bcast = create_broadcast(
            org or self.org,
            user,
            translations=translations,
            base_language=next(iter(translations)),
            groups=groups,
            contacts=contacts,
            urns=urns,
            query=None,
            exclude=exclude,
            template=None,
            template_variables=None,
            schedule=schedule,
        )

        update_fields = []

        if bcast.status != status:
            bcast.status = status
            update_fields.append("status")
        if parent:
            bcast.parent = parent
            update_fields.append("parent")
        if created_on:
            bcast.created_on = created_on
            update_fields.append("created_on")

        if update_fields:
            bcast.save(update_fields=update_fields)

        contacts = set(bcast.contacts.all())
        for group in bcast.groups.all():
            contacts.update(group.contacts.all())

        if not schedule and status != Broadcast.STATUS_PENDING:
            bcast.contact_count = len(contacts)
            bcast.save(update_fields=("contact_count",))

            for contact in contacts:
                translation = bcast.get_translation(contact)
                self._create_msg(
                    contact,
                    translation["text"],
                    Msg.DIRECTION_OUT,
                    channel=None,
                    msg_type=Msg.TYPE_TEXT,
                    attachments=(),
                    quick_replies=(),
                    status=msg_status,
                    created_on=timezone.now(),
                    created_by=user,
                    sent_on=timezone.now(),
                    broadcast=bcast,
                    locale=bcast.base_language,
                )

        return bcast

    def create_flow(self, name: str, *, flow_type=Flow.TYPE_MESSAGE, nodes=None, is_system=False, org=None):
        org = org or self.org
        flow = Flow.create(org, self.admin, name, flow_type=flow_type, is_system=is_system)
        if not nodes:
            nodes = [
                {
                    "uuid": "f3d5ccd0-fee0-4955-bcb7-21613f049eae",
                    "actions": [
                        {"uuid": "f661e3f0-5148-4397-92ef-925629ad444d", "type": "send_msg", "text": "Hey everybody!"}
                    ],
                    "exits": [{"uuid": "72a3f1da-bde1-4549-a986-d35809807be8"}],
                }
            ]
        definition = {
            "uuid": str(uuid4()),
            "name": name,
            "type": Flow.GOFLOW_TYPES[flow_type],
            "revision": 1,
            "spec_version": Flow.CURRENT_SPEC_VERSION,
            "expire_after_minutes": Flow.EXPIRES_DEFAULTS[flow_type],
            "language": "eng",
            "nodes": nodes,
        }

        flow.version_number = definition["spec_version"]
        flow.save(update_fields=("version_number",))
        flow.save_revision(self.admin, definition)

        return flow

    def create_flowstart(
        self,
        flow,
        user,
        typ=FlowStart.TYPE_MANUAL,
        groups=(),
        contacts=(),
        urns=(),
        query="",
        exclude=None,
        params=None,
    ):
        return create_flowstart(
            flow.org,
            user,
            typ=typ,
            flow=flow,
            groups=groups,
            contacts=contacts,
            urns=urns,
            query=query,
            exclude=exclude,
            params=params or {},
        )

    def create_incoming_call(
        self, flow, contact, status=Call.STATUS_COMPLETED, error_reason=None, created_on=None, logs=()
    ):
        """
        Create something that looks like an incoming IVR call handled by mailroom
        """
        call = Call.objects.create(
            uuid=uuid7(),
            org=self.org,
            channel=self.channel,
            direction=Call.DIRECTION_IN,
            contact=contact,
            contact_urn=contact.get_urn(),
            status=status,
            error_reason=error_reason,
            created_on=created_on or timezone.now(),
            duration=15,
            log_uuids=[l.uuid for l in logs or []],
        )
        session = FlowSession.objects.create(
            uuid=uuid7(),
            contact_uuid=contact.uuid,
            status=FlowSession.STATUS_COMPLETED,
            output={"status": "waiting"},
            call_uuid=call.uuid,
            ended_on=timezone.now(),
        )
        FlowRun.objects.create(
            uuid=uuid7(),
            org=self.org,
            flow=flow,
            contact=contact,
            status=FlowRun.STATUS_COMPLETED,
            session_uuid=session.uuid,
            exited_on=timezone.now(),
        )
        Msg.objects.create(
            uuid=uuid7(),
            org=self.org,
            channel=self.channel,
            direction=Msg.DIRECTION_OUT,
            contact=contact,
            contact_urn=contact.get_urn(),
            text="Hello",
            status=Msg.STATUS_SENT,
            folder=Msg.FOLDER_SENT,
            msg_type=Msg.TYPE_VOICE,
            is_android=False,
            sent_on=timezone.now(),
            created_on=timezone.now(),
            modified_on=timezone.now(),
        )

        call.session_uuid = session.uuid
        call.save(update_fields=("session_uuid",))

        return call

    def create_archive(
        self,
        archive_type,
        period,
        start_date,
        records=(),
        *,
        needs_deletion=False,
        deleted_on=None,
        rollup_of=(),
        org=None,
    ):
        assert not (needs_deletion and deleted_on)

        org = org or self.org
        body, md5, size = jsonlgz_encode(records)
        type_code = "run" if archive_type == Archive.TYPE_FLOWRUN else "message"
        date_code = start_date.strftime("%Y%m") if period == "M" else start_date.strftime("%Y%m%d")

        key = f"{org.id}/{type_code}_{period}{date_code}_{md5}.jsonl.gz"
        key = Archive.storage().save(key, body)

        archive = Archive.objects.create(
            uuid=uuid7(),
            org=org,
            archive_type=archive_type,
            size=size,
            hash=md5 if records else None,
            location=f"{Archive.storage().bucket.name}:{key}" if records else None,
            record_count=len(records),
            start_date=start_date,
            period=period,
            build_time=23425,
            needs_deletion=needs_deletion,
            deleted_on=deleted_on,
        )
        if rollup_of:
            Archive.objects.filter(id__in=[a.id for a in rollup_of]).update(rollup=archive)
        return archive

    def create_contact_import(self, path, org=None):
        org = org or self.org
        with open(path, "rb") as f:
            mappings, num_records = ContactImport.try_to_parse(org, f, path)
            return ContactImport.objects.create(
                org=org,
                original_filename=path,
                file=SimpleUploadedFile(f.name, f.read()),
                mappings=mappings,
                num_records=num_records,
                group_name=Path(path).stem.title(),
                created_by=self.admin,
            )

    def create_channel(
        self,
        channel_type: str,
        name: str,
        address: str,
        role=None,
        schemes=None,
        country=None,
        secret=None,
        config=None,
        org=None,
    ) -> Channel:
        channel_type = Channel.get_type_from_code(channel_type)

        return Channel.objects.create(
            org=org or self.org,
            country=country,
            channel_type=channel_type.code,
            name=name,
            address=address,
            config=config or {},
            role=role or Channel.DEFAULT_ROLE,
            secret=secret,
            schemes=schemes or channel_type.schemes,
            created_by=self.admin,
            modified_by=self.admin,
        )

    def create_channel_tally(self, channel, scope: str, day: date, count: int):
        """
        Creates a flushed daily tally for the given channel, e.g. of text:in.
        """
        channel.tallies.create(scope=f"{scope}@{day.isoformat()}", count=count)

    def set_android_sync(self, channel, *, synced_on=None, **kwargs):
        """
        Records the latest sync of an Android channel's phone, merged into its sync state as mailroom does it
        """
        state = {
            "synced_on": (synced_on or timezone.now()).isoformat(),
            "power_source": "AC",
            "power_status": "FUL",
            "power_level": 100,
            "network_type": "WIFI",
            "pending_message_count": 0,
            "retry_message_count": 0,
            "incoming_command_count": 0,
            "outgoing_command_count": 0,
            **kwargs,
        }
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE channels_channel SET sync_state = sync_state || jsonb_build_object('android', %s::jsonb) WHERE id = %s",
                [json.dumps(state), channel.id],
            )

        channel.refresh_from_db(fields=("sync_state",))
        channel.__dict__.pop("last_sync", None)

    def add_android_sync_history(self, channel, *, synced_on=None, **kwargs):
        """
        Adds a sync to the history of an Android channel's phone, as mailroom writes it to DynamoDB
        """
        synced_on = synced_on or timezone.now()
        data = {
            "synced_on": synced_on.isoformat(),
            "power_source": "AC",
            "power_status": "FUL",
            "power_level": 100,
            "network_type": "WIFI",
            "pending_message_count": 0,
            "retry_message_count": 0,
            "incoming_command_count": 0,
            "outgoing_command_count": 0,
            **kwargs,
        }
        dynamo.MAIN.put_item(
            Item={
                "PK": f"cha#{channel.uuid}",
                "SK": f"syn#{uuid7(synced_on)}",
                "OrgID": channel.org_id,
                "TTL": int((synced_on + timedelta(days=7)).timestamp()),
                "Data": data,
            }
        )

    def create_channel_log(self, channel, log_type: str, *, http_logs=(), errors=()) -> dict:
        def is_error():
            if len(errors) > 0:
                return True
            for hlog in http_logs:
                if hlog.get("status_code", 0) >= 400:
                    return True
            return False

        uuid = uuid7()
        created_on = timezone.now()
        expires_on = created_on + timezone.timedelta(days=7)
        pk, sk = ChannelLog._get_key(channel, uuid)
        item = {
            "PK": pk,
            "SK": sk,
            "OrgID": channel.org_id,
            "TTL": int(expires_on.timestamp()),
            "Data": {"type": log_type, "elapsed_ms": 12, "created_on": created_on.isoformat(), "is_error": is_error()},
            "DataGZ": dynamo.dump_jsongz({"http_logs": http_logs, "errors": errors}),
        }

        dynamo.MAIN.put_item(Item=item)

        return ChannelLog._from_item(channel, item)

    def create_airtime_log(self, transfer, log_type: str, *, http_logs=(), errors=(), org=None):
        """
        Adds a log of an airtime transfer's interaction with its provider, as mailroom writes it to DynamoDB
        """
        created_on = timezone.now()
        dynamo.MAIN.put_item(
            Item={
                "PK": f"att#{transfer.uuid}",
                "SK": f"log#{uuid7(created_on)}",
                "OrgID": (org or transfer.org).id,
                "TTL": int((created_on + timedelta(days=7)).timestamp()),
                "Data": {
                    "type": log_type,
                    "elapsed_ms": 12,
                    "created_on": created_on.isoformat(),
                    "is_error": bool(errors),
                },
                "DataGZ": dynamo.dump_jsongz({"http_logs": list(http_logs), "errors": list(errors)}),
            }
        )

    def create_webhook_log(self, flow, url: str, status_code: int, *, created_on=None, org=None) -> str:
        """
        Adds a log of a webhook call made by a flow, as mailroom writes it to DynamoDB
        """
        org = org or flow.org
        created_on = created_on or timezone.now()
        uuid = uuid7(created_on)
        is_error = status_code == 0 or status_code >= 400
        http_log = {
            "url": url,
            "status_code": status_code,
            "request": f"GET {url} HTTP/1.1\r\n\r\n",
            "response": f"HTTP/1.1 {status_code}\r\n\r\n" if status_code else "",
            "elapsed_ms": 12,
            "retries": 0,
            "created_on": created_on.isoformat(),
        }
        dynamo.MAIN.put_item(
            Item={
                "PK": f"org#{org.uuid}#whk#{str(uuid)[-1]}",
                "SK": f"log#{uuid}",
                "OrgID": org.id,
                "TTL": int((created_on + timedelta(days=7)).timestamp()),
                "Data": {
                    "type": "webhook_called",
                    "flow_uuid": str(flow.uuid),
                    "url": url,
                    "status_code": status_code,
                    "elapsed_ms": 12,
                    "created_on": created_on.isoformat(),
                    "is_error": is_error,
                },
                "DataGZ": dynamo.dump_jsongz({"http_logs": [http_log], "errors": []}),
            }
        )
        return str(uuid)

    def create_channel_event(self, channel, urn, event_type, occurred_on=None, extra=None):
        urn_obj = contact_urn_lookup(channel.org, urn)
        if urn_obj:
            contact = urn_obj.contact
        else:
            contact = self.create_contact(urns=[urn])
            urn_obj = contact.urns.get()

        return ChannelEvent.objects.create(
            org=channel.org,
            channel=channel,
            contact=contact,
            contact_urn=urn_obj,
            occurred_on=occurred_on or timezone.now(),
            event_type=event_type,
            extra=extra,
        )

    def create_template(self, name: str, translations: list, org=None, uuid=None):
        template = Template.objects.create(
            uuid=uuid or uuid4(),
            org=org or self.org,
            name=name,
            created_by=self.admin,
            modified_by=self.admin,
        )
        for trans in translations:
            trans.template = template
            trans.save()

        template.update_base()

        return template

    def create_ticket(
        self,
        contact,
        topic=None,
        assignee=None,
        note: str = None,
        opened_on=None,
        opened_by=None,
        opened_in=None,
        closed_on=None,
        closed_by=None,
        outcome=None,
    ):
        if not opened_on:
            opened_on = timezone.now()

        return Ticket.objects.create(
            uuid=uuid7(),
            org=contact.org,
            contact=contact,
            topic=topic or contact.org.default_topic,
            status=Ticket.STATUS_CLOSED if closed_on else Ticket.STATUS_OPEN,
            assignee=assignee,
            opened_on=opened_on,
            opened_by=opened_by,
            opened_in=opened_in,
            closed_on=closed_on,
            outcome=outcome or (Ticket.OUTCOME_RESOLVED if closed_on else None),
        )

    def set_contact_field(self, contact, key, value):
        update_field_locally(self.admin, contact, key, value)

    def write_history_event(self, contact, event: dict):
        data = event.copy()
        uuid = data.pop("uuid")
        expires_on = iso8601.parse_date(event["created_on"]) + timezone.timedelta(days=14)
        pk, sk = Event._get_key(contact, uuid)

        dynamo.HISTORY.put_item(
            Item={
                "PK": pk,
                "SK": sk,
                "OrgID": contact.org_id,
                "TTL": int(expires_on.timestamp()),
                "Data": data,
            }
        )

    def assertChannelTypeOffered(self, claim_url: str, *, in_region: bool = True):
        """
        Asserts the new channel picker on the channel list page offers the channel type with the given claim URL - by
        default as one in the workspace's region rather than only when asked for all regions
        """
        offered = self._get_offered_channel_types()
        self.assertIn(claim_url, offered, f"{claim_url} not offered by the new channel picker")
        if in_region:
            self.assertTrue(offered[claim_url]["in_region"], f"{claim_url} offered but not in region")

    def assertChannelTypeNotOffered(self, claim_url: str):
        """
        Asserts the new channel picker on the channel list page doesn't offer the channel type with the given claim
        URL in the workspace's region
        """
        offered = self._get_offered_channel_types()
        if claim_url in offered:
            self.assertFalse(offered[claim_url]["in_region"], f"{claim_url} offered by the new channel picker")

    def _get_offered_channel_types(self) -> dict:
        response = self.client.get(reverse("channels.channel_list"))
        self.assertEqual(200, response.status_code)
        return {t["claim_url"]: t for t in response.context["claimable_types"]}

    def assertToast(self, response, level, text):
        toasts = json.loads(response.get("X-Temba-Toasts", []))
        for toast in toasts:
            if toast["level"] == level and toast["text"] == text:
                return
        self.fail(f"Toast '{text}'@{level} not found: {toasts}")

    def assertPermissionDenied(self, response, msg=None):
        """
        Asserts that the response is a 403 with the toast that the UI shows for permission denied.
        """
        self.assertEqual(403, response.status_code, msg=msg)
        self.assertToast(response, "error", "You don't have permission to do that.")

    def assertOutbox(self, outbox_index, from_email, subject, body, recipients):
        self.assertEqual(len(mail.outbox), outbox_index + 1)
        email = mail.outbox[outbox_index]
        self.assertEqual(email.from_email, from_email)
        self.assertEqual(email.subject, subject)
        self.assertEqual(email.body, body)
        self.assertEqual(email.recipients(), recipients)

    def assertExcelRow(self, sheet, row_num, values, tz=None):
        """
        Asserts the cell values in the given worksheet row. Date values are converted using the provided timezone.
        """

        expected = []
        for val in values:
            # if expected value is datetime, localize and remove microseconds since Excel doesn't have that accuracy
            if tz and isinstance(val, datetime):
                val = val.astimezone(tz).replace(microsecond=0, tzinfo=None)
            elif isinstance(val, UUID):
                val = str(val)

            expected.append(val)

        actual = []
        for val in list(list(sheet.rows)[row_num]):
            val = val.value
            if val is None:
                val = ""

            actual.append(val)

        self.assertEqual(expected, actual, f"mismatch in row {row_num + 1}")

    def assertExcelSheet(self, sheet, rows, tz=None):
        """
        Asserts the row values in the given worksheet
        """
        self.assertEqual(len(list(sheet.rows)), len(rows))

        for r, row in enumerate(rows):
            self.assertExcelRow(sheet, r, row, tz)

    def assertPathValue(self, container: dict, path: str, expected, msg: str):
        """
        Asserts a value at a path in a container, e.g.
          assertPathValue({"foo": "bar", "zed": 123}, "foo", "bar")
          assertPathValue({"foo": {"bar": 123}}, "foo__bar", 123)
        """
        actual = container
        for key in path.split("__"):
            if key not in actual:
                self.fail(self._formatMessage(msg, f"path {path} not found in {json.dumps(container)}"))
            actual = actual[key]
        self.assertEqual(actual, expected, self._formatMessage(msg, f"value mismatch at {path}"))

    def assertResponseError(self, response, field, message, status_code=400):
        self.assertEqual(status_code, response.status_code)
        body = response.json()
        self.assertIn(field, body)
        self.assertTrue(message, isinstance(body[field], (list, tuple)))
        self.assertIn(message, body[field])

    def assertModalResponse(self, response, *, redirect: str):
        self.assertEqual(200, response.status_code)
        self.assertContains(response, '<div class="success-script">')
        self.assertEqual(redirect, response.get("Temba-Success"))
        self.assertEqual(redirect, response.get("REDIRECT"))

    def upload(self, path: str, content_type="text/plain", name=None):
        with open(path, "rb") as f:
            return SimpleUploadedFile(name or path, content=f.read(), content_type=content_type)

    def anonymous(self, org: Org):
        """
        Makes the given org temporarily anonymous
        """

        return AnonymousOrg(org)

    def mockReadOnly(self, assert_models: set = None):
        return MockReadOnly(self, assert_models=assert_models)

    def getMockImageUpload(self, filename="test.png", width=100, height=100, type="png"):
        f = BytesIO()
        image = Image.new("RGB", (width, height), color="white")
        draw = ImageDraw.Draw(image)
        draw.text((10, 10), filename, fill="black")
        image.save(f, type)
        f.seek(0)

        return SimpleUploadedFile(filename, content=f.read(), content_type="image/png")


class AnonymousOrg:
    """
    Makes the given org temporarily anonymous
    """

    def __init__(self, org):
        self.org = org

    def __enter__(self):
        self.org.is_anon = True
        self.org.save(update_fields=("is_anon",))

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.org.is_anon = False
        self.org.save(update_fields=("is_anon",))


class MockReadOnly:
    """
    Context manager which mocks calls to .using("readonly") on querysets and records the model types. Tally reads of
    earlier days, which pick their connection by alias, are recorded as their tally model and given the default
    connection too, as the readonly connection is outside the test's transaction.
    """

    def __init__(self, test_class, assert_models: set = None):
        self.test_class = test_class
        self.assert_models = assert_models
        self.actual_models = set()

    def __enter__(self):
        def using(qs, alias):
            if alias == "readonly":
                self.actual_models.add(qs.model)
            return qs

        from temba.orgs.models import BaseTally

        get_daily_totals = BaseTally._get_daily_totals.__func__

        def get_daily_totals_on_default(cls, *args, using: str = "default", **kwargs):
            if using == "readonly":
                self.actual_models.add(cls)
            return get_daily_totals(cls, *args, using="default", **kwargs)

        self.patches = [
            patch("django.db.models.query.QuerySet.using", autospec=True, side_effect=using),
            patch.object(BaseTally, "_get_daily_totals", classmethod(get_daily_totals_on_default)),
        ]
        for p in self.patches:
            p.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        for p in self.patches:
            p.stop()

        if self.assert_models:
            self.test_class.assertEqual(self.assert_models, self.actual_models)


class MigrationTest(TembaTest):
    app = None
    migrate_from = None
    migrate_to = None

    def setUp(self):
        assert self.migrate_from and self.migrate_to, (
            "TestCase '{}' must define migrate_from and migrate_to properties".format(type(self).__name__)
        )

        # set up our temba test
        super().setUp()

        # flush deferred constraint checks from the inserts above so that migrations can alter those tables
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        self.migrate_from = [(self.app, self.migrate_from)]
        self.migrate_to = [(self.app, self.migrate_to)]
        executor = MigrationExecutor(connection)
        old_apps = executor.loader.project_state(self.migrate_from).apps

        # Reverse to the original migration
        executor.migrate(self.migrate_from)

        self.setUpBeforeMigration(old_apps)

        # Run the migration to test
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()  # reload.
        executor.migrate(self.migrate_to)

        self.apps = executor.loader.project_state(self.migrate_to).apps

    def setUpBeforeMigration(self, apps):
        pass


def override_brand(**kwargs):
    brand = copy.deepcopy(settings.BRAND)
    brand.update(kwargs)
    return override_settings(BRAND=brand)


def mock_uuids(method=None, *, seed=1234):
    """
    Convenience decorator to override UUID generation in a test.
    """

    from temba.utils import uuid

    def _wrap_test_method(f, instance, *args, **kwargs):
        try:
            uuid.default_generator = uuid.seeded_generator(seed)

            return f(instance, *args, **kwargs)
        finally:
            uuid.default_generator = uuid.real_uuid4

    def actual_decorator(f):
        @wraps(f)
        def wrapper(instance, *args, **kwargs):
            return _wrap_test_method(f, instance, *args, **kwargs)

        return wrapper

    return actual_decorator(method) if method else actual_decorator


def cleanup(*, valkey=False, dynamodb=False, s3=False):
    """
    Explicit cleanup operations to perform after a test method runs.
    """

    def _wrap_test_method(f, instance, *args, **kwargs):
        try:
            return f(instance, *args, **kwargs)
        finally:
            if valkey:
                r = get_valkey_connection()
                r.flushdb()
            if dynamodb:
                dynamo_truncate(dynamo.HISTORY)
                dynamo_truncate(dynamo.MAIN)
            if s3:
                s3client = s3_utils.client()
                for bucket_name in (f"{settings.BUCKET_PREFIX}-default", f"{settings.BUCKET_PREFIX}-archives"):
                    objects = s3client.list_objects_v2(Bucket=bucket_name)
                    for obj in objects.get("Contents", []):
                        s3client.delete_object(Bucket=bucket_name, Key=obj["Key"])

    def actual_decorator(f):
        @wraps(f)
        def wrapper(instance, *args, **kwargs):
            return _wrap_test_method(f, instance, *args, **kwargs)

        return wrapper

    return actual_decorator


def get_contact_search(*, query=None, contacts=None, groups=None):
    if query is not None:
        contact_search = dict(query=query, advanced=True, recipients=[])
        return json.dumps(contact_search)

    if contacts is not None or groups is not None:
        recipients = [{"id": c.uuid, "name": c.name, "type": "contact"} for c in contacts or []]
        recipients += [{"id": g.uuid, "name": g.name, "type": "group"} for g in groups or []]
        contact_search = dict(recipients=recipients, advanced=False)
        return json.dumps(contact_search)
