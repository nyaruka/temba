import logging

import phonenumbers
from smartmin.views import SmartFormView

from django import forms
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from temba import mailroom
from temba.apks.models import Apk
from temba.utils import countries, on_transaction_commit

from ...android.claim import claim_channel
from ...models import Channel
from ...views import ClaimViewMixin

logger = logging.getLogger(__name__)


class ClaimView(ClaimViewMixin, SmartFormView):
    class Form(ClaimViewMixin.Form):
        claim_code = forms.CharField(
            max_length=12, label=_("Claim Code"), help_text=_("Shown in the app on your phone.")
        )
        phone_number = forms.CharField(max_length=15, label=_("Phone Number"))

        def __init__(self, org, *args, **kwargs):
            super().__init__(*args, **kwargs)

            self.org = org

        def clean_claim_code(self):
            claim_code = self.cleaned_data["claim_code"]
            claim_code = claim_code.replace(" ", "").upper()

            # is there a channel with that claim?
            channel = Channel.objects.filter(claim_code=claim_code, deleted_on=None).first()

            if not channel:
                raise forms.ValidationError(_("Invalid claim code, please check and try again."))
            else:
                self.cleaned_data["channel"] = channel

            return claim_code

        def clean_phone_number(self):
            number = self.cleaned_data["phone_number"]

            if "channel" in self.cleaned_data:
                channel = self.cleaned_data["channel"]

                # ensure number is valid for the channel's country
                try:
                    normalized = phonenumbers.parse(number, channel.country.code if channel.country else None)
                    if not phonenumbers.is_possible_number(normalized):
                        raise forms.ValidationError(_("Invalid phone number, try again."))
                except Exception:  # pragma: no cover
                    raise forms.ValidationError(_("Invalid phone number, try again."))

                number = phonenumbers.format_number(normalized, phonenumbers.PhoneNumberFormat.E164)

                # ensure no other active channel has this number
                conflicts = self.org.channels.filter(
                    address=number,
                    deleted_on=None,
                    schemes__overlap=list(self.channel_type.schemes),
                    role=channel.role,
                ).exclude(pk=channel.pk)

                if conflicts.exists():
                    raise forms.ValidationError(_("Another channel has this number. Please remove that channel first."))

            return number

    fields = ("claim_code", "phone_number")
    form_class = Form
    title = _("Connect Android Channel")
    permission = "channels.channel_claim"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["org"] = self.request.org
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["relayer_app"] = Apk.objects.filter(apk_type=Apk.TYPE_RELAYER).order_by("-created_on").first()
        return context

    def get_success_url(self):
        return reverse("channels.channel_list")

    def form_valid(self, form):
        org = self.request.org

        self.object = form.cleaned_data["channel"]

        country = self.object.country
        phone_country = countries.from_tel(self.form.cleaned_data["phone_number"]) or (
            str(self.object.country) if self.object.country else ""
        )

        # always prefer the country of the phone number they are entering if we have one
        if phone_country and phone_country != country:  # pragma: needs cover
            self.object.country = phone_country

        claim_channel(org, self.object, self.form.cleaned_data["phone_number"])

        # mailroom has to see the committed claim, as until then the channel is still in its previous workspace, if any
        on_transaction_commit(self.trigger_sync)

        return super().form_valid(form)

    def trigger_sync(self):
        """
        Nudges the device to sync. This is best effort so a failure mustn't fail a claim that's already been made.
        """
        try:
            mailroom.get_client().android_sync(self.object)
        except Exception as e:
            logger.error(f"Unable to sync a claimed android channel: {str(e)}", exc_info=True)
