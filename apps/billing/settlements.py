from decimal import Decimal

from django.db.models import Sum


ZERO = Decimal('0.00')


def tenant_settlement_summary(tenant):
    from .models import Payment, PaymentRefund, TenantSettlement

    payments = Payment.objects.filter(tenant=tenant, status=Payment.Status.SUCCESS)
    totals = payments.aggregate(
        gross=Sum('amount'),
        commission=Sum('platform_commission_amount'),
        net=Sum('tenant_net_amount'),
    )
    settled = TenantSettlement.objects.filter(tenant=tenant).aggregate(
        total=Sum('amount_paid'),
    )['total'] or ZERO
    refunds = PaymentRefund.objects.filter(
        payment__tenant=tenant,
    ).aggregate(
        total=Sum('amount'),
        tenant_share=Sum('tenant_amount_reversed'),
        platform_share=Sum('platform_commission_reversed'),
    )
    gross = totals['gross'] or ZERO
    commission = totals['commission'] or ZERO
    gross_refunds = refunds['total'] or ZERO
    tenant_refund_share = refunds['tenant_share'] or ZERO
    platform_refund_share = refunds['platform_share'] or ZERO
    net = (totals['net'] or ZERO) - tenant_refund_share
    outstanding = net - settled
    return {
        'gross_collected': gross,
        'platform_commission': commission,
        'gross_refunds': gross_refunds,
        'tenant_refund_share': tenant_refund_share,
        'platform_refund_share': platform_refund_share,
        'tenant_net': net,
        'settled': settled,
        'outstanding': outstanding,
        'amount_to_recover': max(-outstanding, ZERO),
    }
