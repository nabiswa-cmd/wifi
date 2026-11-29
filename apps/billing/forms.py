from django import forms
from django.core.exceptions import ValidationError

from apps.tenants.models import Tenant, TenantPayoutProfile

from .models import PaymentRefund, TenantSettlement
from .settlements import tenant_settlement_summary


class PaymentRefundAdminForm(forms.ModelForm):
    class Meta:
        model = PaymentRefund
        fields = ('payment', 'amount', 'reversal_reference', 'reason')


class TenantSettlementAdminForm(forms.ModelForm):
    class Meta:
        model = TenantSettlement
        fields = ('tenant', 'amount_paid', 'transaction_reference', 'note')

    def clean(self):
        cleaned = super().clean()
        tenant = cleaned.get('tenant')
        amount = cleaned.get('amount_paid')
        if not tenant or amount is None:
            return cleaned

        Tenant.objects.select_for_update().get(pk=tenant.pk)
        payout = TenantPayoutProfile.objects.filter(tenant=tenant).first()
        if not payout or not payout.destination:
            self.add_error('tenant', 'Save the tenant payout destination before recording a settlement.')
            return cleaned

        if amount <= 0:
            self.add_error('amount_paid', 'Settlement amount must be greater than zero.')
            return cleaned

        outstanding = tenant_settlement_summary(tenant)['outstanding']
        if amount > outstanding:
            self.add_error(
                'amount_paid',
                f'Amount exceeds the tenant balance available for settlement ({outstanding:.2f}).',
            )
        if not cleaned.get('transaction_reference', '').strip():
            self.add_error('transaction_reference', 'Enter the transfer reference for the manual payment.')
        return cleaned
