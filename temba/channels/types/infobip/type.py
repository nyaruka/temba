from django.utils.translation import gettext_lazy as _

from temba.contacts.models import URN

from ...models import ChannelType, ConfigUI
from .views import ClaimView


class InfobipType(ChannelType):
    """
    An Infobip channel (https://www.infobip.com/)
    """

    code = "IB"
    name = "Infobip"
    category = ChannelType.Category.PHONE

    schemes = [URN.TEL_SCHEME]

    claim_blurb = _(
        "%(link)s is a global communications platform with direct connections to mobile networks around the world. "
        "Connect a number you have with Infobip to send and receive SMS, and MMS where your number supports it."
    ) % {"link": '<a target="_blank" href="https://www.infobip.com/">Infobip</a>'}
    claim_view = ClaimView

    # inbound messages and delivery reports both arrive at the receive URL, which needs more explaining than a list
    # of endpoints, so the steps are in config_steps.html
    config_ui = ConfigUI(
        blurb=_(
            "To finish configuring this channel, you'll need to set up webhooks on your Infobip account so that it "
            "sends this channel the messages your number receives, and reports on the messages it sends."
        ),
    )
