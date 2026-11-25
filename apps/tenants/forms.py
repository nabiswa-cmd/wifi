import re

from django import forms
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .models import TenantDarajaSettings, TenantPayoutProfile


class TenantBusinessNameForm(forms.Form):
    business_name = forms.CharField(
        max_length=150,
        label='Business or ISP name',
        required=False,
        widget=forms.TextInput(attrs={'id': 'google-business-name'}),
    )


class TenantSignupForm(forms.Form):
    business_name = forms.CharField(
        max_length=150,
        label='Business or ISP name (optional; you can add it after sign-up)',
        required=False,
    )
    owner_name = forms.CharField(max_length=150, label='Your name')
    email = forms.EmailField(max_length=254)
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
        strip=False,
        label='Password',
    )
    password_confirmation = forms.CharField(
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
        strip=False,
        label='Confirm password',
    )

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get('password')
        confirmation = cleaned_data.get('password_confirmation')
        if password and confirmation and password != confirmation:
            self.add_error('password_confirmation', 'The passwords do not match.')
        if password:
            try:
                validate_password(password)
            except ValidationError as error:
                self.add_error('password', error)
        return cleaned_data


class TenantSignupVerificationForm(forms.Form):
    code = forms.CharField(
        max_length=6,
        min_length=6,
        strip=True,
        widget=forms.TextInput(attrs={
            'autocomplete': 'one-time-code',
            'inputmode': 'numeric',
            'pattern': '[0-9]{6}',
        }),
    )

    def clean_code(self):
        code = self.cleaned_data['code']
        if not re.fullmatch(r'[0-9]{6}', code):
            raise forms.ValidationError('Enter the six-digit code from your email.')
        return code


_DARAJA_SECRET_FIELDS = ('consumer_key', 'consumer_secret', 'passkey')


class TenantDarajaSettingsAdminForm(forms.ModelForm):
    clear_consumer_key = forms.BooleanField(required=False, label='Remove saved consumer key')
    clear_consumer_secret = forms.BooleanField(required=False, label='Remove saved consumer secret')
    clear_passkey = forms.BooleanField(required=False, label='Remove saved passkey')

    class Meta:
        model = TenantDarajaSettings
        fields = (
            'tenant', 'environment', 'account_type', 'shortcode', 'till_number',
            'consumer_key', 'clear_consumer_key',
            'consumer_secret', 'clear_consumer_secret',
            'passkey', 'clear_passkey',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._existing_secrets = {}
        if self.instance.pk:
            self._existing_secrets = {
                name: getattr(self.instance, name)
                for name in _DARAJA_SECRET_FIELDS
            }
        for name in _DARAJA_SECRET_FIELDS:
            self.fields[name].widget = forms.PasswordInput(attrs={'autocomplete': 'new-password'})
            self.fields[name].required = False
            self.fields[name].help_text = 'Leave blank to keep the current value.'

    def clean(self):
        cleaned_data = super().clean()
        for name in _DARAJA_SECRET_FIELDS:
            if cleaned_data.get(f'clear_{name}'):
                cleaned_data[name] = ''
            elif not cleaned_data.get(name):
                cleaned_data[name] = self._existing_secrets.get(name, '')
        return cleaned_data


class TenantPayoutProfileForm(forms.ModelForm):
    class Meta:
        model = TenantPayoutProfile
        fields = ('method', 'recipient_name', 'destination', 'bank_name', 'notes')
        widgets = {
            'destination': forms.TextInput(attrs={'autocomplete': 'off'}),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'recipient_name': 'Recipient or account holder',
            'destination': 'Phone number or account number',
            'bank_name': 'Bank name',
            'notes': 'Additional payment instructions',
        }
        help_texts = {
            'destination': 'Platform administrators can view this to arrange manual settlement.',
            'notes': 'Optional details needed to identify or send the payment.',
        }
