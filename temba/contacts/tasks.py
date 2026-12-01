import itertools
import logging

from celery import shared_task

from temba.users.models import User
from temba.utils.crons import cron_task

from .models import Contact, ContactGroup, ContactGroupCount, ContactImport

logger = logging.getLogger(__name__)


@shared_task
def soft_delete_contacts(user_id, contact_ids):
    """
    Soft deletes the given contacts
    """
    user = User.objects.get(pk=user_id)

    for id_batch in itertools.batched(contact_ids, 100):
        batch = Contact.objects.filter(id__in=id_batch, is_active=True).prefetch_related("urns")
        for contact in batch:
            contact.soft_delete(user)


@shared_task
def import_contacts_task(import_id):
    """
    Import contacts from a spreadsheet
    """
    ContactImport.objects.select_related("org", "created_by").get(id=import_id).start()


@shared_task
def purge_group_task(group_id):
    """
    Purges a soft deleted group
    """
    ContactGroup.objects.get(id=group_id)._purge()


@cron_task(lock_timeout=7200)
def squash_group_counts():
    """
    Squashes our ContactGroupCounts into single rows per ContactGroup
    """
    ContactGroupCount.squash()


@shared_task
def purge_contact(contact_id):
    contact = Contact.objects.filter(id=contact_id).first()

    if contact and not contact.is_active:
        contact._purge()


# the previous names of the tasks above, so that tasks queued by older code during a deploy still run


@shared_task
def release_contacts(user_id, contact_ids):  # pragma: no cover
    soft_delete_contacts(user_id, contact_ids)


@shared_task
def release_group_task(group_id):  # pragma: no cover
    purge_group_task(group_id)


@shared_task
def full_release_contact(contact_id):  # pragma: no cover
    purge_contact(contact_id)
