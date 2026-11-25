from django import forms

from apps.billing.utils import normalize_phone_number

from .models import SmsMessage
from .services import MAX_TEXT_LENGTH


class SmsActivationForm(forms.Form):
    phone_number = forms.CharField(
        max_length=24,
        label='M-Pesa number',
        widget=forms.TextInput(attrs={'autocomplete': 'tel', 'placeholder': '0712345678'}),
    )

    def clean_phone_number(self):
        phone_number = normalize_phone_number(self.cleaned_data['phone_number'])
        if not phone_number:
            raise forms.ValidationError('Enter a valid Kenyan M-Pesa number.')
        return phone_number


class SmsComposeForm(forms.Form):
    audience = forms.ChoiceField(choices=SmsMessage.Audience.choices, label='Send to')
    custom_numbers = forms.CharField(
        required=False,
        label='Phone numbers',
        widget=forms.Textarea(attrs={'rows': 3, 'placeholder': '0712345678, 0723456789'}),
        help_text='Only used for "Specific phone numbers". Separate with commas, spaces or new lines.',
    )
    body = forms.CharField(
        label='Message',
        max_length=MAX_TEXT_LENGTH,
        widget=forms.Textarea(attrs={'rows': 4, 'maxlength': MAX_TEXT_LENGTH}),
        help_text='Your business name is added at the start automatically.',
    )
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)
