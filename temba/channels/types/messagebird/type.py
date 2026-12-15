from django.utils.translation import gettext_lazy as _

from temba.contacts.models import URN

from ...models import ChannelType, ConfigUI
from .views import SUPPORTED_TIMEZONES, ClaimView


class MessageBirdType(ChannelType):
    """
    An MessageBird channel
    """

    code = "MBD"
    name = "Messagebird"
    category = ChannelType.Category.PHONE
    search_terms = ("bird",)

    schemes = [URN.TEL_SCHEME]
    available_timezones = SUPPORTED_TIMEZONES

    claim_blurb = _(
        "%(link)s, now part of Bird, offers SMS numbers and short codes in over 30 countries. Connect one you have "
        "with them to send and receive SMS, and MMS where your number supports it."
    ) % {"link": '<a target="_blank" href="https://bird.com/">Messagebird</a>'}
    claim_view = ClaimView

    config_ui = ConfigUI(
        blurb=_(
            "To finish configuring this channel, you'll have to configure the Messagebird to send raw received SMS messages to "
            "the URL below either with a flow or by registering the webhook with them. Configure the status URL under "
            "Developer Settings to receive status updates for your messages."
        ),
        endpoints=[
            ConfigUI.Endpoint(
                courier="receive",
                label=_("Receive URL"),
                help=_("Webhook address for inbound messages to this address."),
            ),
            ConfigUI.Endpoint(
                courier="status",
                label=_("Status URL"),
                help=_("Webhook address for message status calls to this address."),
            ),
        ],
    )
