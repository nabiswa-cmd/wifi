from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from apps.platform.models import PlatformAuditEvent

from .models import Payment, PaymentRefund


@transaction.atomic
def record_verified_manual_refund(*, payment_id, amount, reversal_reference, reason, verified_by):
    payment = Payment._base_manager.select_for_update().get(pk=payment_id)
    if payment.status != Payment.Status.SUCCESS:
        raise ValidationError('Only a successful customer payment can be refunded.')

    amount = Decimal(amount)
    refunded_total = PaymentRefund.objects.filter(payment=payment).aggregate(
        total=Sum('amount'),
    )['total'] or Decimal('0.00')
    if amount <= 0 or refunded_total + amount > payment.amount:
        raise ValidationError('Refund total must be positive and cannot exceed the payment amount.')

    tenant_reversed_before = PaymentRefund.objects.filter(payment=payment).aggregate(
        total=Sum('tenant_amount_reversed'),
    )['total'] or Decimal('0.00')
    tenant_share = Decimal('100.00') - payment.platform_commission_percent
    tenant_reversed_after = (
        (refunded_total + amount) * tenant_share / Decimal('100')
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    tenant_amount_reversed = tenant_reversed_after - tenant_reversed_before
    platform_commission_reversed = amount - tenant_amount_reversed

    refund = PaymentRefund(
        payment=payment,
        amount=amount,
        tenant_amount_reversed=tenant_amount_reversed,
        platform_commission_reversed=platform_commission_reversed,
        reversal_reference=reversal_reference.strip(),
        reason=reason.strip(),
        verified_by=verified_by,
    )
    refund.full_clean()
    refund.save()
    PlatformAuditEvent.objects.create(
        actor=verified_by,
        action='billing.manual_refund_verified',
        target_tenant_id=payment.tenant_id,
        target_model='billing.PaymentRefund',
        target_id=str(refund.pk),
        reason=refund.reason,
        metadata={
            'payment_id': payment.pk,
            'amount': str(refund.amount),
            'tenant_amount_reversed': str(refund.tenant_amount_reversed),
            'platform_commission_reversed': str(refund.platform_commission_reversed),
        },
    )
    return refund
