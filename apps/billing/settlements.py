from decimal import Decimal

from django.db.models import Sum


ZERO = Decimal('0.00')


def tenant_settlement_summary(tenant):
    from .models import Payment, TenantSettlement

    payments = Payment.objects.filter(tenant=tenant, status=Payment.Status.SUCCESS)
    totals = payments.aggregate(
        gross=Sum('amount'),
        commission=Sum('platform_commission_amount'),
        net=Sum('tenant_net_amount'),
    )
    settled = TenantSettlement.objects.filter(tenant=tenant).aggregate(
        total=Sum('amount_paid'),
    )['total'] or ZERO
    gross = totals['gross'] or ZERO
    commission = totals['commission'] or ZERO
    net = totals['net'] or ZERO
    return {
        'gross_collected': gross,
        'platform_commission': commission,
        'tenant_net': net,
        'settled': settled,
        'outstanding': net - settled,
    }
