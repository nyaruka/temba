import gc
import logging
from datetime import timedelta

from celery import shared_task

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from temba.channels.models import ChannelTally
from temba.flows.models import FlowTally
from temba.knowledge.models import ArticleTally
from temba.users.models import User
from temba.utils.crons import cron_task
from temba.utils.models import delete_in_batches

from .models import Export, Invitation, ItemCount, Org, OrgImport, OrgMembership, OrgTally


@cron_task()
def update_members_seen():
    """
    Updates last_seen_on for OrgMemberships. We do this in a task every 60 seconds rather than on every request
    """
    membership_ids = OrgMembership.get_seen()
    if membership_ids:
        OrgMembership.objects.filter(id__in=membership_ids).update(last_seen_on=timezone.now())


@shared_task
def perform_import(import_id):
    OrgImport.objects.get(id=import_id).perform()


@shared_task
def perform_export(export_id):
    """
    Perform an export
    """
    try:
        Export.objects.select_related("org", "created_by").get(id=export_id).perform()
    finally:
        gc.collect()


@cron_task()
def trim_exports():
    trim_before = timezone.now() - settings.RETENTION_PERIODS["export"]

    num_deleted = 0
    for export in Export.objects.filter(created_on__lt=trim_before):
        export.delete()
        num_deleted += 1

    return {"deleted": num_deleted}


@cron_task(lock_timeout=7200)
def restart_stalled_exports():
    now = timezone.now()
    window = now - timedelta(hours=1)

    exports = Export.objects.filter(modified_on__lte=window).exclude(
        status__in=[Export.STATUS_COMPLETE, Export.STATUS_FAILED]
    )
    for export in exports:
        perform_export.delay(export.id)


@cron_task(lock_timeout=7200)
def expire_invitations():
    now = timezone.now()

    num_expired = 0
    for invitation in Invitation.objects.filter(
        status=Invitation.STATUS_PENDING, created_on__lt=now - settings.INVITATION_VALIDITY
    ):
        invitation.expire()
        num_expired += 1

    num_deleted, _ = (
        Invitation.objects.exclude(status=Invitation.STATUS_PENDING)
        .filter(modified_on__lt=now - Invitation.RETAIN_FOR)
        .delete()
    )

    return {"expired": num_expired, "deleted": num_deleted}


@cron_task()
def suspend_restricted_orgs():
    """
    Suspends restricted orgs whose time to resolve the restriction is up
    """
    now = timezone.now()
    restricted = Org.objects.filter(deleted_on=None, parent=None, status=Org.STATUS_RESTRICTED, suspends_on__lte=now)

    num_suspended = 0
    for org_id in restricted.values_list("id", flat=True):
        # the org may have been reactivated or given more time since we fetched it, and locking it means that can't
        # happen between checking and suspending it - a reactivation that comes after will undo the suspension
        with transaction.atomic():
            org = Org.objects.select_for_update().get(id=org_id)
            if org.status == Org.STATUS_RESTRICTED and org.suspends_on and org.suspends_on <= now:
                org.suspend()
                num_suspended += 1

    return {"suspended": num_suspended}


@cron_task()
def delete_suspended_orgs():
    """
    Deletes suspended orgs whose time to be reactivated is up, except those with children which aren't suspended,
    since deleting an org deletes its children too
    """
    now = timezone.now()
    due = Org.objects.filter(deleted_on=None, status=Org.STATUS_SUSPENDED, deletes_on__lte=now).order_by("deletes_on")

    num_deleted, num_skipped, num_failed = 0, 0, 0
    for org_id in due.values_list("id", flat=True):
        try:
            # locked like when suspending, so that a reactivation can't happen between checking and deleting
            with transaction.atomic():
                org = Org.objects.select_for_update().get(id=org_id)
                if (
                    not org.deleted_on
                    and org.status == Org.STATUS_SUSPENDED
                    and org.deletes_on
                    and org.deletes_on <= now
                ):
                    if org.children.filter(deleted_on=None).exclude(status=Org.STATUS_SUSPENDED).exists():
                        num_skipped += 1
                        continue

                    org.soft_delete(User.get_system_user())
                    num_deleted += 1
        except Exception:
            # one org failing mustn't hold up the others
            logging.exception(f"exception while deleting suspended org #{org_id}")
            num_failed += 1

    return {"deleted": num_deleted, "skipped": num_skipped, "failed": num_failed}


@cron_task(lock_timeout=7 * 24 * 60 * 60)
def purge_deleted_orgs():
    # for each org that was soft deleted over 7 days ago, delete it for real
    week_ago = timezone.now() - timedelta(days=Org.DELETE_DELAY_DAYS)

    num_deleted, num_failed = 0, 0

    for org in Org.objects.filter(deleted_on__lt=week_ago, purged_on=None).order_by("deleted_on"):
        start = timezone.now()

        try:
            counts = org.delete()
        except Exception:  # pragma: no cover
            logging.exception(f"exception while deleting '{org.name}' (#{org.id})")
            num_failed += 1
            continue

        seconds = (timezone.now() - start).total_seconds()
        stats = " ".join([f"{k}={v}" for k, v in counts.items()])
        logging.warning(f"successfully deleted '{org.name}' (#{org.id}) in {seconds} seconds ({stats})")
        num_deleted += 1

    return {"deleted": num_deleted, "failed": num_failed}


@cron_task(lock_timeout=7200)
def squash_item_counts():
    ItemCount.squash()


@cron_task(lock_timeout=7200)
def trim_tallies():
    today = timezone.now().date()

    num_deleted = 0
    for model in (OrgTally, FlowTally, ChannelTally, ArticleTally):
        num_deleted += delete_in_batches(model.objects.filter(expires_on__lt=today), pk="pk")

    return {"deleted": num_deleted}
