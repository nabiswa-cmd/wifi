from django.contrib import admin
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from apps.mikrotik.services import connect_payment_device
from apps.tenants.models import Tenant, TenantPayoutProfile
from .forms import PaymentRefundAdminForm, TenantSettlementAdminForm
from .models import (
    EarningsAdjustment, EarningsPeriod, Payment, ShareIncreaseRequest, Shareholder,
    PlatformBillingNotice, PlatformInvoice, PlatformPayment, PlatformPlan,
    PaymentCallbackAudit, PaymentRefund, ShareholderPayout, Subscription, TenantSettlement,
    TenantSubscription, WithdrawalRequest,
)
from .refunds import record_verified_manual_refund
from .settlements import tenant_settlement_summary


def _resolve_subscription(payment):
    """
    payment.subscription (the direct OneToOne) only exists for the ONE
    payment that originally created a Subscription row. Under the
    default EXTEND renewal behavior, every later top-up/renewal payment
    for the same customer shares that same Subscription without ever
    getting its own link   so checking the direct FK alone makes every
    renewal payment look like it has no subscription at all, when its
    money in fact correctly extended the real one. This mirrors the
    fallback already used in billing/views.py (payment_status,
    reconnect_by_code).
    """
    return getattr(payment, 'subscription', None) or Subscription.objects.filter(
        customer_id=payment.customer_id,
        status=Subscription.Status.ACTIVE,
        expiry_time__gt=timezone.now(),
    ).order_by('-expiry_time').first() 


class SubscriptionInline(admin.StackedInline):
    model = Subscription
    fk_name = 'payment'
    extra = 0
    readonly_fields = ('customer', 'package', 'status', 'mikrotik_username',
                        'activation_time', 'expiry_time', 'router_jobs_link')
    fields = readonly_fields
    can_delete = False

    def router_jobs_link(self, obj):
        if not obj.mikrotik_username:
            return ' '
        url = (reverse('admin:mikrotik_mikrotikjob_changelist')
               + f'?q={obj.mikrotik_username}')
        return format_html('<a href="{}">View MikroTik jobs for {}</a>', url, obj.mikrotik_username)
    router_jobs_link.short_description = 'Router status'


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    """
    Search by M-Pesa code, phone, or name to find a payment someone's
    messaged you about, tick it, then run "Reconnect selected"  pushes
    a fresh BYPASS_MAC via connect_payment_device using the MAC already
    on file for THIS payment (payment-scoped, so this can never
    accidentally touch a different payment's device).
    """
    list_display = (
        'customer', 'package', 'amount', 'status', 'mpesa_receipt_number',
        'mac_address', 'device_status', 'created_at',
    )
    list_filter = ('status', 'package')
    search_fields = ('phone_number', 'checkout_request_id', 'mpesa_receipt_number', 'customer__full_name')
    readonly_fields = ('checkout_request_id', 'merchant_request_id', 'raw_callback_payload')
    readonly_fields += ('refunds_summary',)

    inlines = [SubscriptionInline]
    actions = ['reconnect_selected']

    def device_status(self, obj):
        sub = _resolve_subscription(obj)
        if sub and not sub.is_currently_entitled():
            return format_html('<span style="color:#f85149">expired</span>')
        session = obj.sessions.filter(status='ACTIVE').order_by('-login_time').first()
        if not session and sub:
            session = sub.sessions.filter(status='ACTIVE').order_by('-login_time').first()
        if session:
            return format_html('<span style="color:#3fb950">online \u2022 {}</span>', session.mac_address)
        return format_html('<span style="color:#d29922">not connected</span>')
    device_status.short_description = 'Device'

    def refunds_summary(self, obj):
        return ', '.join(
            f'{refund.amount} ({refund.reversal_reference})'
            for refund in obj.refunds.order_by('verified_at')
        ) or 'No verified refunds'
    refunds_summary.short_description = 'Verified refunds'

    @admin.action(description="Reconnect selected customers' devices (uses saved MAC)")
    def reconnect_selected(self, request, queryset):
        done, skipped = 0, []
        for payment in queryset.select_related('customer'):
            if payment.status != Payment.Status.SUCCESS:
                skipped.append(f'#{payment.id}: payment not successful')
                continue
            if not payment.mac_address:
                skipped.append(f'#{payment.id}: no MAC on file  never connected via the hotspot')
                continue
            sub = _resolve_subscription(payment)
            if not sub or not sub.is_currently_entitled():
                skipped.append(f'#{payment.id}: no active/entitled subscription')
                continue
            fake_request = RequestFactory().get('/', {'mac': payment.mac_address})
            warning = connect_payment_device(fake_request, payment)
            (skipped.append(f'#{payment.id}: {warning}') if warning else None)
            done += warning is None
        if done:
            self.message_user(request, f'{done} device(s) re-queued  check MikroTikJob shortly for BYPASS_MAC status.')
        if skipped:
            self.message_user(request, 'Skipped: ' + '; '.join(skipped), level='WARNING')


@admin.register(PaymentCallbackAudit)
class PaymentCallbackAuditAdmin(admin.ModelAdmin):
    list_display = ('outcome', 'result_code', 'payment_id', 'created_at')
    list_filter = ('outcome', 'created_at')
    search_fields = ('checkout_request_hash', 'payload_sha256')
    readonly_fields = (
        'payment', 'checkout_request_hash', 'payload_sha256',
        'result_code', 'outcome', 'created_at',
    )

    def has_view_permission(self, request, obj=None):
        return True

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PaymentRefund)
class PaymentRefundAdmin(admin.ModelAdmin):
    form = PaymentRefundAdminForm
    raw_id_fields = ('payment',)
    list_display = ('payment', 'amount', 'reversal_reference', 'verified_by', 'verified_at')
    search_fields = (
        'payment__mpesa_receipt_number', 'payment__phone_number',
        'reversal_reference', 'payment__tenant__name',
    )
    readonly_fields = (
        'tenant_amount_reversed', 'platform_commission_reversed',
        'verified_by', 'verified_at', 'created_at',
    )
    fields = (
        'payment', 'amount', 'reversal_reference', 'reason',
        'tenant_amount_reversed', 'platform_commission_reversed',
        'verified_by', 'verified_at', 'created_at',
    )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change:
            return
        refund = record_verified_manual_refund(
            payment_id=form.cleaned_data['payment'].pk,
            amount=form.cleaned_data['amount'],
            reversal_reference=form.cleaned_data['reversal_reference'],
            reason=form.cleaned_data['reason'],
            verified_by=request.user,
        )
        obj.pk = refund.pk
        obj.verified_by = refund.verified_by
        obj.verified_at = refund.verified_at

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ('customer', 'package', 'status', 'activation_source', 'activation_time', 'expiry_time')
    list_filter = ('status', 'activation_source')
    search_fields = ('customer__full_name', 'customer__phone_number')


@admin.register(PlatformPlan)
class PlatformPlanAdmin(admin.ModelAdmin):
    list_display = ('name', 'code', 'price', 'currency', 'interval_months', 'is_trial', 'is_active')
    list_filter = ('is_active', 'is_trial', 'currency')
    search_fields = ('name', 'code')

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and not (obj and obj.is_trial)

    def get_readonly_fields(self, request, obj=None):
        if obj:
            fields = ['code', 'is_trial']
            if obj.is_trial:
                fields.append('is_active')
            return tuple(fields)
        return ()


@admin.register(TenantSubscription)
class TenantSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'plan', 'status', 'current_period_end', 'auto_renew')
    list_filter = ('status', 'plan')
    search_fields = ('tenant__name', 'tenant__slug')
    readonly_fields = ('auto_renew',)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.status == TenantSubscription.Status.TRIAL:
            obj.tenant.status = Tenant.Status.TRIAL
            obj.tenant.trial_ends_at = obj.current_period_end
            obj.tenant.save(update_fields=['status', 'trial_ends_at', 'updated_at'])
        elif obj.status == TenantSubscription.Status.ACTIVE:
            obj.tenant.status = Tenant.Status.ACTIVE
            obj.tenant.trial_ends_at = None
            obj.tenant.save(update_fields=['status', 'trial_ends_at', 'updated_at'])
        elif obj.status == TenantSubscription.Status.SUSPENDED:
            obj.tenant.status = Tenant.Status.SUSPENDED
            obj.tenant.save(update_fields=['status', 'updated_at'])


@admin.register(PlatformInvoice)
class PlatformInvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'tenant', 'plan', 'amount', 'currency', 'status', 'created_at')
    list_filter = ('status', 'currency', 'plan')
    search_fields = ('invoice_number', 'tenant__name', 'tenant__slug')
    readonly_fields = tuple(field.name for field in PlatformInvoice._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlatformPayment)
class PlatformPaymentAdmin(admin.ModelAdmin):
    list_display = ('invoice', 'phone_number', 'amount', 'status', 'mpesa_receipt_number', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('invoice__invoice_number', 'checkout_request_id', 'mpesa_receipt_number')
    readonly_fields = tuple(field.name for field in PlatformPayment._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlatformBillingNotice)
class PlatformBillingNoticeAdmin(admin.ModelAdmin):
    list_display = ('subscription', 'kind', 'email', 'status', 'attempt_count', 'sent_at')
    list_filter = ('kind', 'status')
    search_fields = ('subscription__tenant__name', 'email')
    readonly_fields = tuple(field.name for field in PlatformBillingNotice._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Shareholder)
class ShareholderAdmin(admin.ModelAdmin):
    """
    Main-Admin-only editing surface for the cap table (Section: Revenue
    Visibility for All Shareholders). The user linked here must have a
    StaffProfile with Role.SHAREHOLDER so they land on the shareholder
    revenue dashboard instead of the operational one on login.
    """
    list_display = ('full_name', 'user', 'share_quantity', 'contribution', 'percentage', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('full_name', 'user__username')
    readonly_fields = ('percentage',)


@admin.register(ShareIncreaseRequest)
class ShareIncreaseRequestAdmin(admin.ModelAdmin):
    """
    Full-visibility fallback for the Company; day to day approval/
    rejection happens on the branded Revenue page instead (see
    apps/core/views.py:decide_share_increase).
    """
    list_display = ('shareholder', 'share_quantity', 'contribution_amount', 'status', 'decided_by', 'created_at')
    list_filter = ('status',)
    search_fields = ('shareholder__full_name',)
    readonly_fields = ('decided_by', 'decided_at')


@admin.register(WithdrawalRequest)
class WithdrawalRequestAdmin(admin.ModelAdmin):
    """
    Kept here as a full-visibility fallback for the Company; day to day
    approval/rejection happens on the branded Revenue page instead (see
    apps/core/views.py:decide_withdrawal), which is what shareholders use.
    """
    list_display = ('shareholder', 'amount', 'period_start', 'status', 'payment_phone', 'decided_by', 'created_at')
    list_filter = ('status', 'period_start')
    search_fields = ('shareholder__full_name', 'payment_phone', 'payment_account_name')
    readonly_fields = ('decided_by', 'decided_at')

class EarningsAdjustmentInline(admin.TabularInline):
    """
    The "increase or reduce" section. Add a row with a signed amount
    (+500 / -200) and a reason. Saved rows are read-only on purpose: to
    undo one, add an opposite row, so there is always a clean trail.
    Only the open cycle can be adjusted; a closed one is already frozen.
    """
    model = EarningsAdjustment
    extra = 1
    fields = ('amount', 'note', 'created_by', 'created_at')
    readonly_fields = ('created_by', 'created_at')

    def has_add_permission(self, request, obj=None):
        return obj is not None and obj.is_open and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EarningsPeriod)
class EarningsPeriodAdmin(admin.ModelAdmin):
    list_display = ('label', 'start_at', 'end_at', 'mpesa_total', 'adjustments', 'displayed_total',
                    'distributable_profit', 'paid_out_at')
    readonly_fields = ('mpesa_total', 'adjustments', 'displayed_total', 'revenue', 'subscription_cost',
                       'distributable_profit', 'closed_by', 'paid_out_at', 'paid_out_by', 'tenant')
    inlines = [EarningsAdjustmentInline]

    @admin.display(description='M-Pesa total (calculated)')
    def mpesa_total(self, obj):
        return f'KSh {obj.compute_mpesa_revenue():,.2f}' if obj.pk else '-'

    @admin.display(description='Manual adjustments')
    def adjustments(self, obj):
        return f'{obj.adjustment_total():+,.2f}' if obj.pk else '-'

    @admin.display(description='Earnings shown on dashboard')
    def displayed_total(self, obj):
        if not obj.pk:
            return '-'
        return f'KSh {obj.compute_revenue():,.2f}' if obj.is_open else f'KSh {(obj.revenue or 0):,.2f}'

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for inst in instances:
            if isinstance(inst, EarningsAdjustment) and inst.pk is None:
                inst.created_by = request.user
            inst.save()
        formset.save_m2m()


@admin.register(ShareholderPayout)
class ShareholderPayoutAdmin(admin.ModelAdmin):
    list_display = ('period', 'shareholder', 'percentage', 'earnings', 'amount_paid', 'status', 'paid_at', 'emailed_at')
    list_filter = ('status', 'period')


@admin.register(TenantSettlement)
class TenantSettlementAdmin(admin.ModelAdmin):
    form = TenantSettlementAdminForm
    list_display = (
        'tenant', 'amount_paid', 'tenant_amount_due', 'method',
        'transaction_reference', 'settled_by', 'settled_at',
    )
    list_filter = ('method', 'settled_at')
    search_fields = ('tenant__name', 'tenant__slug', 'transaction_reference', 'recipient_name')
    readonly_fields = (
        'gross_collected', 'platform_commission', 'tenant_amount_due',
        'method', 'recipient_name', 'destination', 'bank_name',
        'settled_by', 'settled_at',
    )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change:
            return
        summary = tenant_settlement_summary(obj.tenant)
        payout = TenantPayoutProfile.objects.get(tenant=obj.tenant)
        obj.gross_collected = summary['gross_collected']
        obj.platform_commission = summary['platform_commission']
        obj.tenant_amount_due = summary['outstanding']
        obj.method = payout.method
        obj.recipient_name = payout.recipient_name
        obj.destination = payout.destination
        obj.bank_name = payout.bank_name
        obj.settled_by = request.user
        super().save_model(request, obj, form, change)

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return tuple(field.name for field in obj._meta.fields)
        return self.readonly_fields
