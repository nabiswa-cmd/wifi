from django import forms


class TenantAccessStartForm(forms.Form):
    reason = forms.CharField(
        min_length=12,
        max_length=300,
        widget=forms.Textarea(attrs={'rows': 3}),
        help_text='Explain the customer or operational issue requiring access.',
    )


class TenantDeleteForm(forms.Form):
    confirmation = forms.CharField(
        max_length=100,
        label='Type the tenant slug to confirm',
        help_text='This permanently removes tenant data. This action cannot be undone.',
    )

    def __init__(self, *args, tenant, **kwargs):
        self.tenant = tenant
        super().__init__(*args, **kwargs)

    def clean_confirmation(self):
        confirmation = self.cleaned_data['confirmation'].strip()
        if confirmation != self.tenant.slug:
            raise forms.ValidationError('The tenant slug does not match.')
        return confirmation

