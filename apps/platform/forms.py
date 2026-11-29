from django import forms


class TenantAccessStartForm(forms.Form):
    reason = forms.CharField(
        min_length=12,
        max_length=300,
        widget=forms.Textarea(attrs={'rows': 3}),
        help_text='Explain the customer or operational issue requiring access.',
    )

