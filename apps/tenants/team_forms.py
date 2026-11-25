from django import forms

from apps.accounts.models import Role, StaffProfile, User

from .models import TenantMembership


class TenantStaffInviteForm(forms.Form):
    email = forms.EmailField(max_length=254)
    first_name = forms.CharField(max_length=150, required=False)
    last_name = forms.CharField(max_length=150, required=False)
    role = forms.ModelChoiceField(queryset=Role.objects.none())

    def __init__(self, *args, tenant, allowed_role_names, **kwargs):
        super().__init__(*args, **kwargs)
        self.tenant = tenant
        self.fields['role'].queryset = Role.objects.filter(
            name__in=allowed_role_names,
        ).order_by('name')

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        users = list(User._base_manager.filter(email__iexact=email).order_by('pk')[:2])
        if len(users) > 1:
            raise forms.ValidationError(
                'This email is associated with more than one account. Ask the platform owner to resolve it.'
            )
        if users:
            user = users[0]
            if not user.is_active:
                raise forms.ValidationError('This account is disabled and cannot be added.')
            if TenantMembership.objects.filter(tenant=self.tenant, user=user).exists():
                raise forms.ValidationError(
                    'This account already belongs to this tenant. Change its role or status in the team list.'
                )
            profile = StaffProfile.objects.filter(user=user).first()
            if profile and not profile.is_active_staff:
                raise forms.ValidationError(
                    'This account has staff access disabled. Ask the platform owner for help.'
                )
        return email


class TenantMembershipForm(forms.ModelForm):
    role = forms.ModelChoiceField(queryset=Role.objects.none())

    class Meta:
        model = TenantMembership
        fields = ('role', 'is_active')

    def __init__(self, *args, allowed_role_names, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['role'].queryset = Role.objects.filter(
            name__in=allowed_role_names,
        ).order_by('name')
