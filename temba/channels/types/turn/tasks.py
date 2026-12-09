import logging

import requests
from celery import shared_task
from django_valkey import get_valkey_connection

from temba.channels.models import Channel

logger = logging.getLogger(__name__)


@shared_task
def refresh_turn_whatsapp_tokens():
    r = get_valkey_connection()
    if r.get("refresh_turn_whatsapp_tokens"):  # pragma: no cover
        return

    with r.lock("refresh_turn_whatsapp_tokens", 1800):
        # iterate across each of our whatsapp channels and get a new token
        for channel in Channel.objects.filter(deleted_on=None, channel_type="TRN").order_by("id"):
            try:
                url = channel.config[Channel.CONFIG_BASE_URL] + "/v1/users/login"

                resp = requests.post(
                    url,
                    auth=(channel.config[Channel.CONFIG_USERNAME], channel.config[Channel.CONFIG_PASSWORD]),
                    timeout=10,
                )

                if resp.status_code != 200:
                    continue

                channel.config[Channel.CONFIG_AUTH_TOKEN] = resp.json()["users"][0]["token"]
                channel.save(update_fields=["config"])
            except Exception as e:
                logger.error(f"Error refreshing whatsapp tokens: {str(e)}", exc_info=True)
