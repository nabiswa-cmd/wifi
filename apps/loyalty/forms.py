from django import forms

from apps.packages.models import InternetPackage

from .models import LoyaltyConfig, LoyaltyReward


class LoyaltyConfigForm(forms.ModelForm):
    class Meta:
        model = LoyaltyConfig
        fields = (
            'enabled',
            'ksh_per_point',
            'max_rebate_percent',
            'expiry_days',
            'include_past_purchases',
            'backdate_past_purchases',
            'max_redemptions_per_30_days',
            'voucher_valid_days',
        )

    def clean_ksh_per_point(self):
        value = self.cleaned_data['ksh_per_point']
        if value <= 0:
            raise forms.ValidationError('The spend required to earn a point must be above zero.')
        return value


class LoyaltyRewardForm(forms.ModelForm):
    class Meta:
        model = LoyaltyReward
        fields = ('package', 'points_cost', 'is_active', 'display_order')

    def __init__(self, *args, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['package'].queryset = InternetPackage.objects.filter(
            tenant=tenant,
        ).order_by('display_order', 'name')

    def clean_points_cost(self):
        value = self.cleaned_data['points_cost']
        if value < 1:
            raise forms.ValidationError('A reward must cost at least one point.')
        return value
