import re

from django import forms
from django.core.exceptions import ValidationError

from apps.mikrotik.models import MikroTikProfile, MikroTikRouter

from .models import InternetPackage


class MikroTikProfileForm(forms.ModelForm):
    router = forms.ModelChoiceField(
        queryset=MikroTikRouter.objects.none(),
        help_text='Choose the router where this profile is already configured.',
    )

    class Meta:
        model = MikroTikProfile
        fields = ('router', 'service_type', 'profile_name', 'rate_limit')
        help_texts = {
            'profile_name': 'Must exactly match an existing Hotspot or PPP profile on this router.',
            'rate_limit': 'Optional RouterOS limit such as 2M/5M.',
        }

    def __init__(self, *args, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        self.tenant = tenant
        self.fields['router'].queryset = MikroTikRouter.objects.filter(
            tenant=tenant,
            is_active=True,
        ).order_by('name')

    def clean_profile_name(self):
        name = self.cleaned_data['profile_name'].strip()
        if not name or any(character in name for character in ('\r', '\n', '\0')):
            raise ValidationError('Enter a profile name without line breaks.')
        return name

    def clean_rate_limit(self):
        rate_limit = self.cleaned_data['rate_limit'].strip()
        if rate_limit and not re.fullmatch(r'\d+[kKmMgG]?/\d+[kKmMgG]?', rate_limit):
            raise ValidationError('Use a RouterOS rate such as 2M/5M.')
        return rate_limit

    def clean(self):
        cleaned_data = super().clean()
        router = cleaned_data.get('router')
        service_type = cleaned_data.get('service_type')
        profile_name = cleaned_data.get('profile_name')
        if router and service_type and profile_name:
            duplicate = MikroTikProfile.objects.filter(
                tenant=self.tenant,
                router=router,
                service_type=service_type,
                profile_name=profile_name,
            )
            if self.instance.pk:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                self.add_error('profile_name', 'This router profile is already registered.')
        return cleaned_data

    def save(self, commit=True):
        profile = super().save(commit=False)
        profile.tenant = self.tenant
        if commit:
            profile.save()
            self.save_m2m()
        return profile


class InternetPackageForm(forms.ModelForm):
    class Meta:
        model = InternetPackage
        fields = (
            'name',
            'description',
            'price',
            'duration',
            'duration_unit',
            'download_speed_kbps',
            'upload_speed_kbps',
            'data_allowance_mb',
            'unlimited_data',
            'fup_limit_mb',
            'device_limit',
            'mikrotik_profile',
            'is_active',
            'is_featured',
            'display_order',
        )
        help_texts = {
            'mikrotik_profile': 'The profile is used when provisioning router access. Register the matching router profile first.',
            'fup_limit_mb': 'Monitoring threshold only; it does not throttle access.',
        }
        widgets = {
            'description': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        self.tenant = tenant
        self.fields['mikrotik_profile'].queryset = MikroTikProfile.objects.filter(
            tenant=tenant,
            router__tenant=tenant,
            router__is_active=True,
        ).select_related('router').order_by('router__name', 'service_type', 'profile_name')
        self.fields['mikrotik_profile'].required = False

    def clean_price(self):
        price = self.cleaned_data['price']
        if price <= 0 or price > 100000:
            raise ValidationError('Enter a price greater than zero and no more than 100,000.')
        return price

    def clean_duration(self):
        duration = self.cleaned_data['duration']
        if duration < 1:
            raise ValidationError('Package duration must be at least one unit.')
        return duration

    def clean(self):
        cleaned_data = super().clean()
        profile = cleaned_data.get('mikrotik_profile')
        if cleaned_data.get('is_active') and not profile:
            self.add_error(
                'mikrotik_profile',
                'Choose a router profile before making this package available to customers.',
            )
        if profile and profile.tenant_id != self.tenant.pk:
            self.add_error('mikrotik_profile', 'Choose a profile belonging to this business.')
        return cleaned_data

    def save(self, commit=True):
        package = super().save(commit=False)
        package.tenant = self.tenant
        if commit:
            package.save()
            self.save_m2m()
        return package
