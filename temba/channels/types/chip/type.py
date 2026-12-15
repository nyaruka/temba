from django.utils.translation import gettext_lazy as _

from temba.contacts.models import URN

from ...models import ChannelType, ConfigUI
from .views import ClaimView, UpdateForm


class ChipType(ChannelType):
    """
    A WebChat channel which lets visitors on a website chat via an embedded widget.
    """

    code = "CHP"
    name = "WebChat"
    category = ChannelType.Category.SOCIAL_MEDIA
    search_terms = ("website", "widget")

    schemes = [URN.WEBCHAT_SCHEME]

    claim_blurb = _("Chat with visitors on your website via an embedded chat widget.")
    claim_view = ClaimView

    update_form = UpdateForm

    config_ui = ConfigUI()  # has own template

    has_logs = False  # message transport is internal to the platform

    def is_available_to(self, org, user):
        available = user.is_staff

        return available, available

    def is_recommended_to(self, org, user):
        return False
