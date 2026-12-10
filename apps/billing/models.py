

"""
Billing app: Payment + Subscription, the heart of Sections 10-12, 32.

Hard rule encoded here: subscriptions are activated only after confirmed
payment success, never from the STK-push-initiation view or client-reported
status.
"""
import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from apps.tenants.managers import TenantScopedManager
from apps.tenants.context import get_current_tenant
from apps.tenants.fields import EncryptedTextField
from apps.tenants.models import Tenant, TenantOwnedModel, TenantScopedModel
from apps.mikrotik.credentials import access_token_hash, new_access_token

# Flat monthly platform/subscription cost deducted from Company Revenue
# before the remainder is split among shareholders (see Shareholder below).
# Kept as a plain constant rather than a settings value since it's a
# business figure, not deployment config  change here if it's ever revised.
SUBSCRIPTION_COST = Decimal('5500.00')


def _new_platform_invoice_number():
    return f'LI-{uuid.uuid4().hex[:16].upper()}'


class Payment(TenantScopedModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        VERIFYING = 'VERIFYING', 'Verifying'
        SUCCESS = 'SUCCESS', 'Success'
        FAILED = 'FAILED', 'Failed'
        CANCELLED = 'CANCELLED', 'Cancelled'
        TIMEOUT = 'TIMEOUT', 'Timeout'
        REFUNDED = 'REFUNDED', 'Refunded'

    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.PROTECT, related_name='payments', default=1,
    )
    customer = models.ForeignKey('customers.Customer', on_delete=models.PROTECT, related_name='payments')
    package = models.ForeignKey('packages.InternetPackage', on_delete=models.PROTECT, related_name='payments')

    phone_number = models.CharField(max_length=20)
    # Captured from the hotspot's redirect querystring at the moment the
    # customer clicked "Pay" (see initiate_purchase). Carried through to
    # mpesa_callback  which runs minutes later, server-to-server from
    # Safaricom, with no browser/device context of its own  so THIS is
    # the only place that knows which physical device to grant access to.
    mac_address = models.CharField(max_length=17, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    # Daraja identifiers  CheckoutRequestID is unique so a duplicate
    # callback can never create a second Payment/Subscription (Section 32).
    checkout_request_id = models.CharField(max_length=64, unique=True, blank=True, null=True)
    merchant_request_id = models.CharField(max_length=64, blank=True, null=True)
    mpesa_receipt_number = models.CharField(max_length=32, blank=True, null=True)
    transaction_timestamp = models.DateTimeField(blank=True, null=True)

    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING, db_index=True)
    platform_commission_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    platform_commission_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tenant_net_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    raw_callback_payload = models.JSONField(blank=True, null=True)
    access_token_hash = models.CharField(max_length=64, blank=True)
    last_verification_at = models.DateTimeField(blank=True, null=True)
    verification_attempts = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantScopedManager()

    class Meta:
        db_table = 'billing_payment'
        indexes = [models.Index(fields=['status', 'created_at'])]
        constraints = [
            models.UniqueConstraint(
                fields=['mpesa_receipt_number'],
                condition=(
                    models.Q(mpesa_receipt_number__isnull=False)
                    & ~models.Q(mpesa_receipt_number='')
                ),
                name='unique_payment_mpesa_receipt',
            ),
        ]

    def __str__(self):
        return f'{self.customer} - KSh {self.amount} ({self.status})'

    def issue_access_token(self):
        token = new_access_token()
        self.access_token_hash = access_token_hash(token)
        return token

    def mark_success(self, receipt: str, transaction_time, raw_payload: dict):
        """
        Called only after STK Query confirms the provider callback. The
        verification service guards this transition with a row lock.
        """
        if self.status == self.Status.SUCCESS:
            return  # already processed  no-op, not an error
        tenant = self.tenant
        commission_percent = tenant.platform_commission_percent
        commission_amount = (
            self.amount * commission_percent / Decimal('100')
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.status = self.Status.SUCCESS
        self.platform_commission_percent = commission_percent
        self.platform_commission_amount = commission_amount
        self.tenant_net_amount = self.amount - commission_amount
        self.mpesa_receipt_number = receipt
        self.transaction_timestamp = transaction_time
        self.raw_callback_payload = raw_payload
        self.save(update_fields=['status', 'mpesa_receipt_number', 'transaction_timestamp',
                                  'raw_callback_payload', 'platform_commission_percent',
                                  'platform_commission_amount', 'tenant_net_amount', 'updated_at'])


class PaymentCallbackAudit(models.Model):
    class Outcome(models.TextChoices):
        UNKNOWN_CHECKOUT = 'UNKNOWN_CHECKOUT', 'Unknown checkout'
        INVALID_METADATA = 'INVALID_METADATA', 'Invalid callback metadata'
        PAYMENT_MISMATCH = 'PAYMENT_MISMATCH', 'Amount or receipt mismatch'
        RECEIPT_REUSED = 'RECEIPT_REUSED', 'Receipt already used'

    payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='callback_audits',
    )
    checkout_request_hash = models.CharField(max_length=64, db_index=True)
    payload_sha256 = models.CharField(max_length=64)
    result_code = models.CharField(max_length=32)
    outcome = models.CharField(max_length=32, choices=Outcome.choices)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'billing_paymentcallbackaudit'
        constraints = [
            models.UniqueConstraint(
                fields=['checkout_request_hash', 'payload_sha256', 'outcome'],
                name='unique_payment_callback_audit_event',
            ),
        ]
        ordering = ['-created_at']


class PaymentRefund(models.Model):
    payment = models.ForeignKey(
        Payment,
        on_delete=models.PROTECT,
        related_name='refunds',
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    tenant_amount_reversed = models.DecimalField(max_digits=10, decimal_places=2)
    platform_commission_reversed = models.DecimalField(max_digits=10, decimal_places=2)
    reversal_reference = models.CharField(max_length=64, unique=True)
    reason = models.CharField(max_length=255)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='verified_payment_refunds',
    )
    verified_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_paymentrefund'
        ordering = ['-verified_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='payment_refund_amount_positive',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(tenant_amount_reversed__gte=0)
                    & models.Q(platform_commission_reversed__gte=0)
                ),
                name='payment_refund_splits_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    amount=models.F('tenant_amount_reversed') + models.F('platform_commission_reversed'),
                ),
                name='payment_refund_split_matches_amount',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.amount is None or self.amount <= 0:
            errors['amount'] = 'Refund amount must be greater than zero.'
        if self.payment_id and self.payment.status != Payment.Status.SUCCESS:
            errors['payment'] = 'Only successful customer payments can be refunded.'
        if not self.reversal_reference or not self.reversal_reference.strip():
            errors['reversal_reference'] = 'Enter the verified M-Pesa reversal reference.'
        if not self.reason or not self.reason.strip():
            errors['reason'] = 'Enter why this refund was issued.'
        if (
            self.tenant_amount_reversed is None
            or self.platform_commission_reversed is None
            or self.tenant_amount_reversed < 0
            or self.platform_commission_reversed < 0
            or self.amount != self.tenant_amount_reversed + self.platform_commission_reversed
        ):
            errors['tenant_amount_reversed'] = 'The refund allocation must add up to the gross refund.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'Refund {self.amount} for payment {self.payment_id}'


class TenantSettlement(TenantOwnedModel):
    class Method(models.TextChoices):
        MPESA = 'MPESA', 'M-Pesa'
        BANK = 'BANK', 'Bank transfer'
        OTHER = 'OTHER', 'Other'

    amount_paid = models.DecimalField(max_digits=14, decimal_places=2)
    gross_collected = models.DecimalField(max_digits=14, decimal_places=2)
    platform_commission = models.DecimalField(max_digits=14, decimal_places=2)
    tenant_amount_due = models.DecimalField(max_digits=14, decimal_places=2)
    method = models.CharField(max_length=8, choices=Method.choices)
    recipient_name = models.CharField(max_length=150, blank=True)
    destination = EncryptedTextField(blank=True)
    bank_name = models.CharField(max_length=100, blank=True)
    transaction_reference = models.CharField(max_length=64, blank=True)
    note = models.CharField(max_length=255, blank=True)
    settled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    settled_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'billing_tenantsettlement'
        ordering = ['-settled_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'transaction_reference'],
                condition=~models.Q(transaction_reference=''),
                name='unique_tenant_settlement_reference',
            ),
        ]

    def __str__(self):
        return f'{self.tenant} settlement {self.amount_paid} ({self.settled_at:%Y-%m-%d})'


class Subscription(TenantScopedModel):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        ACTIVE = 'ACTIVE', 'Active'
        EXPIRED = 'EXPIRED', 'Expired'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        CANCELLED = 'CANCELLED', 'Cancelled'

    class ActivationSource(models.TextChoices):
        MPESA = 'MPESA', 'M-Pesa payment'
        VOUCHER = 'VOUCHER', 'Voucher'
        MANUAL = 'MANUAL', 'Manual (staff)'

    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.PROTECT, related_name='subscriptions', default=1,
    )
    customer = models.ForeignKey('customers.Customer', on_delete=models.PROTECT, related_name='subscriptions')
    package = models.ForeignKey('packages.InternetPackage', on_delete=models.PROTECT, related_name='subscriptions')
    payment = models.OneToOneField(
        Payment, on_delete=models.SET_NULL, null=True, blank=True, related_name='subscription'
    )
    voucher = models.ForeignKey(
        'vouchers.Voucher', on_delete=models.SET_NULL, null=True, blank=True, related_name='subscriptions'
    )

    activation_time = models.DateTimeField(blank=True, null=True)
    expiry_time = models.DateTimeField(blank=True, null=True, db_index=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING, db_index=True)
    activation_source = models.CharField(max_length=10, choices=ActivationSource.choices, default=ActivationSource.MPESA)

    mikrotik_username = models.CharField(max_length=64, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantScopedManager()

    class Meta:
        db_table = 'billing_subscription'
        indexes = [models.Index(fields=['status', 'expiry_time'])]

    def __str__(self):
        return f'{self.customer} - {self.package} ({self.status})'
    def cutoff_all_devices(self):
        """
        Disconnects every device currently online on this subscription 
        router-side (disable_user + unbypass_mac) and database-side
        (InternetSession closed with a logout_time). This is the ONE place
        that must run any time a subscription stops being usable, for
        ANY reason: natural expiry (expire_subscriptions), or being
        CANCELLED outright by activate_from_payment's IMMEDIATE renewal
        path replacing it with a fresh subscription.
        """
        import logging
        from apps.mikrotik.models import InternetSession
        from apps.mikrotik.services import MikroTikConnectionError, get_mikrotik_service

        logger = logging.getLogger(__name__)
        now = timezone.now()

        sessions = list(
            self.sessions.filter(status=InternetSession.Status.ACTIVE).select_related('router')
        )
        profile = getattr(self.package, 'mikrotik_profile', None)
        pppoe = bool(profile and profile.service_type == profile.ServiceType.PPPOE)
        for session in sessions:
            router = session.router
            if router and (session.mac_address or session.mikrotik_username):
                try:
                    service = get_mikrotik_service(router)
                    if pppoe:
                        username = session.mikrotik_username or session.mac_address
                        service.disable_pppoe_user(username)
                        service.disconnect_pppoe_user(username)
                    else:
                        service.disable_user(session.mac_address)
                        service.unbypass_mac(session.mac_address)
                        service.disconnect_user(session.mikrotik_username or session.mac_address)
                except MikroTikConnectionError as exc:
                    logger.warning(
                        'Could not apply router cleanup for subscription %s, '
                        'device %s: %s', self.id, session.mikrotik_username or session.mac_address, exc,
                    )
            session.status = InternetSession.Status.CLOSED
            session.logout_time = now
            session.save(update_fields=['status', 'logout_time'])
        return sessions
    def is_currently_entitled(self) -> bool:
        """
        The single source of truth for 'does this customer have Internet
        right now', per Section 11  never inferred client-side.
        """
        return (
            self.status == self.Status.ACTIVE
            and self.expiry_time is not None
            and self.expiry_time > timezone.now()
        )

    @classmethod
    def activate_from_payment(cls, customer, package, payment):
        """
        Root-cause fix: every successful payment gets its own, fully
        independent Subscription   never merged into, or cancelling,
        any other. The old EXTEND/QUEUE/IMMEDIATE branching is gone:
        IMMEDIATE used to CANCEL and cut off whatever was already active
        (the exact bug where a KSh 5 top-up killed a still-valid KSh 35
        session); EXTEND merged two different payments' time into one
        shared expiry, making it impossible to tell which payment still
        "owned" a connected device once one of them should have expired.

        Multiple simultaneous ACTIVE subscriptions per customer, each
        with its own device (see connect_payment_device), are now the
        correct, expected state   not an edge case to guard against.

        Called ONLY after Payment.mark_success()   i.e. only from a
        verified Daraja callback (Section 17's idempotency guard already
        lives there, unchanged).
        """
        now = timezone.now()
        duration = package.duration_as_timedelta()

        new_sub = cls.objects.create(
            customer=customer, package=package, payment=payment,
            activation_time=now, expiry_time=now + duration, status=cls.Status.ACTIVE,
        )

        # Customer.current_package/package_expiry are a denormalized
        # display convenience ONLY   nothing anywhere makes an
        # entitlement/expiry decision from them, that's always read from
        # Subscription.expiry_time directly. Safe to just show whichever
        # active subscription runs longest.
        latest = cls.objects.filter(
            customer=customer, status=cls.Status.ACTIVE, expiry_time__gt=now
        ).order_by('-expiry_time').first()
        if latest:
            customer.current_package = latest.package
            customer.package_expiry = latest.expiry_time
            customer.save(update_fields=['current_package', 'package_expiry', 'updated_at'])

        return new_sub

    @classmethod
    def activate_from_voucher(cls, customer, package, voucher):
        """
        Same root-cause fix as activate_from_payment: every redeemed
        voucher gets its own independent Subscription, never merged into
        or cancelling another one.
        """
        now = timezone.now()
        duration = package.duration_as_timedelta()

        new_sub = cls.objects.create(
            customer=customer, package=package, voucher=voucher,
            activation_source=cls.ActivationSource.VOUCHER,
            activation_time=now, expiry_time=now + duration, status=cls.Status.ACTIVE,
        )

        latest = cls.objects.filter(
            customer=customer, status=cls.Status.ACTIVE, expiry_time__gt=now
        ).order_by('-expiry_time').first()
        if latest:
            customer.current_package = latest.package
            customer.package_expiry = latest.expiry_time
            customer.save(update_fields=['current_package', 'package_expiry', 'updated_at'])

        return new_sub


class PlatformPlan(models.Model):
    code = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='KES')
    interval_months = models.PositiveSmallIntegerField(default=1)
    is_trial = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    max_routers = models.PositiveIntegerField(blank=True, null=True)
    max_staff = models.PositiveIntegerField(blank=True, null=True)
    max_customers = models.PositiveIntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_platformplan'
        ordering = ['price', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['is_trial'],
                condition=models.Q(is_trial=True),
                name='unique_platform_trial_plan',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.currency = self.currency.upper()
        if self.is_trial and self.price != Decimal('0.00'):
            errors['price'] = 'The trial plan must be free.'
        elif not self.is_trial and self.price <= Decimal('0.00'):
            errors['price'] = 'Paid plans must have a price greater than zero.'
        if self.interval_months < 1:
            errors['interval_months'] = 'The billing interval must be at least one month.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.name} ({self.currency} {self.price})'


class TenantSubscription(models.Model):
    class Status(models.TextChoices):
        TRIAL = 'TRIAL', 'Trial'
        ACTIVE = 'ACTIVE', 'Active'
        PAST_DUE = 'PAST_DUE', 'Past due'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        CANCELLED = 'CANCELLED', 'Cancelled'
        LEGACY = 'LEGACY', 'Legacy review'

    tenant = models.OneToOneField(
        'tenants.Tenant',
        on_delete=models.PROTECT,
        related_name='platform_subscription',
    )
    plan = models.ForeignKey(
        PlatformPlan,
        on_delete=models.PROTECT,
        related_name='tenant_subscriptions',
        blank=True,
        null=True,
    )
    status = models.CharField(max_length=12, choices=Status.choices, db_index=True)
    auto_renew = models.BooleanField(
        default=False,
        help_text='Automatic M-Pesa charging is not supported; tenant admins initiate each renewal.',
    )
    current_period_start = models.DateTimeField(blank=True, null=True)
    current_period_end = models.DateTimeField(blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_tenantsubscription'

    def __str__(self):
        return f'{self.tenant} platform subscription ({self.status})'


class PlatformInvoice(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PAID = 'PAID', 'Paid'
        VOID = 'VOID', 'Void'

    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.PROTECT,
        related_name='platform_invoices',
    )
    subscription = models.ForeignKey(
        TenantSubscription,
        on_delete=models.PROTECT,
        related_name='invoices',
    )
    plan = models.ForeignKey(PlatformPlan, on_delete=models.PROTECT, related_name='invoices')
    invoice_number = models.CharField(
        max_length=40,
        unique=True,
        default=_new_platform_invoice_number,
    )
    idempotency_key = models.CharField(max_length=200, unique=True)
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3)
    due_at = models.DateTimeField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING, db_index=True)
    paid_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_platforminvoice'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['tenant', 'status', 'created_at'])]

    def __str__(self):
        return f'{self.invoice_number} - {self.tenant}'


class PlatformPayment(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        VERIFYING = 'VERIFYING', 'Awaiting Daraja verification'
        PAID = 'PAID', 'Paid'
        FAILED = 'FAILED', 'Failed'
        REJECTED = 'REJECTED', 'Rejected'

    invoice = models.ForeignKey(
        PlatformInvoice,
        on_delete=models.PROTECT,
        related_name='payments',
    )
    phone_number = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    checkout_request_id = models.CharField(max_length=64, unique=True, blank=True, null=True)
    merchant_request_id = models.CharField(max_length=64, blank=True)
    callback_result_code = models.CharField(max_length=16, blank=True)
    callback_amount = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    mpesa_receipt_number = models.CharField(max_length=32, unique=True, blank=True, null=True)
    raw_callback_payload = models.JSONField(blank=True, null=True)
    rejection_reason = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    verification_attempts = models.PositiveIntegerField(default=0)
    last_verification_at = models.DateTimeField(blank=True, null=True)
    verified_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_platformpayment'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'created_at'])]

    def __str__(self):
        return f'{self.invoice.invoice_number} - {self.amount} ({self.status})'


class PlatformBillingNotice(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        SENT = 'SENT', 'Sent'
        FAILED = 'FAILED', 'Failed'

    subscription = models.ForeignKey(
        TenantSubscription,
        on_delete=models.PROTECT,
        related_name='billing_notices',
    )
    idempotency_key = models.CharField(max_length=255, unique=True)
    kind = models.CharField(max_length=24)
    email = models.EmailField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_attempt_at = models.DateTimeField(blank=True, null=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_platformbillingnotice'
        ordering = ['created_at']

    def __str__(self):
        return f'{self.kind} notice for {self.subscription.tenant}'


class Shareholder(TenantOwnedModel):
    """
    One row per shareholder. Deliberately separate from StaffProfile: a
    shareholder's login/role gates WHICH revenue dashboard they land on
    (see apps/core/views.py:revenue_dashboard), while this model holds
    the ownership figures that dashboard must keep private between
    shareholders (share_quantity, contribution, percentage, earnings).

    Only the Company (Role.SUPER_ADMIN) can ever see every row; a
    shareholder's own view of this data is restricted, in the view
    layer, to their own single row plus company-wide totals.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='shareholders',
    )
    full_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    share_quantity = models.PositiveIntegerField(default=0)
    contribution = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    # Auto-derived in save() as contribution / total shareholder investment.
    percentage = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'), editable=False)
    is_active = models.BooleanField(default=True)

    # Default payout details, editable ONLY by the shareholder from their
    # own account page (see core.views.my_account). Auto-filled onto every
    # new withdrawal request so they don't have to retype them each time;
    # left free to override on the request form itself for a one-off send.
    payment_phone = models.CharField(
        max_length=20, blank=True,
        help_text="Default payout phone number, auto-filled onto every new withdrawal request.",
    )
    payment_account_name = models.CharField(
        max_length=150, blank=True,
        help_text="Default payout account name, auto-filled onto every new withdrawal request.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_shareholder'
        ordering = ['-percentage']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'user'], name='unique_shareholder_user_per_tenant'),
        ]

    def __str__(self):
        return self.full_name or (self.user.get_username() if self.user_id else f'Shareholder {self.pk}')

    def save(self, *args, **kwargs):
        from django.db import transaction
        from apps.tenants.context import get_current_tenant

        tenant = get_current_tenant()
        tenant_id = tenant.pk if tenant else self.tenant_id
        is_new = self.pk is None
        previous_contribution = None
        if not is_new:
            previous_contribution = type(self)._base_manager.filter(pk=self.pk).values_list(
                'contribution', flat=True,
            ).first()
        contribution_changed = is_new or previous_contribution != self.contribution

        with transaction.atomic():
            if tenant_id:
                Tenant.objects.select_for_update().get(pk=tenant_id)
            investments = type(self)._base_manager.filter(tenant_id=tenant_id)
            if self.pk:
                investments = investments.exclude(pk=self.pk)
            total_investment = (
                investments.aggregate(total=models.Sum('contribution'))['total'] or Decimal('0.00')
            ) + Decimal(self.contribution or 0)
            self.percentage = (
                (Decimal(self.contribution) * Decimal('100') / total_investment).quantize(Decimal('0.01'))
                if total_investment > 0 else Decimal('0.00')
            )
            if contribution_changed and kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'percentage', 'updated_at'}
            super().save(*args, **kwargs)

            if contribution_changed:
                shareholders = type(self)._base_manager.filter(tenant_id=self.tenant_id)
                total_investment = shareholders.aggregate(
                    total=models.Sum('contribution'),
                )['total'] or Decimal('0.00')
                for shareholder in shareholders.only('pk', 'contribution').iterator():
                    percentage = (
                        (Decimal(shareholder.contribution) * Decimal('100') / total_investment)
                        .quantize(Decimal('0.01'))
                        if total_investment > 0 else Decimal('0.00')
                    )
                    type(self)._base_manager.filter(pk=shareholder.pk).update(percentage=percentage)

    def earnings_for(self, distributable_profit) -> Decimal:
        """Individual Shareholder Earnings = Distributable Profit x share %."""
        return (Decimal(distributable_profit) * self.percentage / Decimal('100')).quantize(Decimal('0.01'))

    @staticmethod
    def distributable_profit(company_revenue, expenses=0, subscription_cost=None) -> Decimal:
        """Distributable profit is revenue less subscription and recorded expenses."""
        from apps.core.models import SystemSettings
        if subscription_cost is None:
            subscription_cost = SystemSettings.load().subscription_cost
        profit = Decimal(company_revenue) - Decimal(subscription_cost) - Decimal(expenses)
        return profit if profit > 0 else Decimal('0.00')

    def withdrawn_or_pending_for(self, period_start) -> Decimal:
        """
        Sum of this shareholder's own withdrawal requests for a given
        calendar month that already count against their balance  PENDING
        (awaiting a decision) and PAID (already sent) both hold; only
        REJECTED requests free up the amount again.
        """
        total = self.withdrawal_requests.filter(
            period_start=period_start,
            status__in=[WithdrawalRequest.Status.PENDING, WithdrawalRequest.Status.PAID],
        ).aggregate(total=models.Sum('amount'))['total']
        return total or Decimal('0.00')

    def available_to_withdraw(self, distributable_profit, period_start) -> Decimal:
        """Earnings for the period, minus whatever's already requested/paid against it."""
        remaining = self.earnings_for(distributable_profit) - self.withdrawn_or_pending_for(period_start)
        return remaining if remaining > 0 else Decimal('0.00')


class WithdrawalRequest(TenantOwnedModel):
    """
    A shareholder's request to withdraw their earnings for a given
    calendar month. Payouts are manual for now  the Company sends the
    money himself (he is the one paying them), so approving a request
    goes straight to PAID; there is no separate "approved but not yet
    paid" state to track while that's true.

    `payment_phone` / `payment_account_name` are exactly the details a
    manual M-Pesa send needs today, and are named so they can be handed
    straight to the Safaricom B2C ("saf dev") app later without a data
    migration  at that point approving a request can trigger the payout
    automatically instead of just recording that it happened.
    """
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PAID = 'PAID', 'Paid'
        REJECTED = 'REJECTED', 'Rejected'

    shareholder = models.ForeignKey(Shareholder, on_delete=models.CASCADE, related_name='withdrawal_requests')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    period_start = models.DateField(help_text='First day of the calendar month this withdrawal is drawn against.')

    # Where the money should go  collected fresh on every request so it
    # always reflects where the shareholder wants THIS payout sent.
    payment_phone = models.CharField(max_length=20)
    payment_account_name = models.CharField(max_length=150, blank=True)
    note = models.CharField(max_length=255, blank=True)

    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)

    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_shareholder_withdrawal_requests',
    )
    decided_at = models.DateTimeField(blank=True, null=True)
    rejection_reason = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_withdrawalrequest'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.shareholder} - KSh {self.amount} ({self.status})'

    def approve_and_pay(self, by_user):
        """
        Main-Admin-only (enforced in the view). Manual payouts mean the
        Company only clicks this once the money is already sent, so
        this marks PAID directly rather than going through a separate
        "approved" holding state.
        """
        self.status = self.Status.PAID
        self.decided_by = by_user
        self.decided_at = timezone.now()
        self.save(update_fields=['status', 'decided_by', 'decided_at', 'updated_at'])

    def reject(self, by_user, reason=''):
        self.status = self.Status.REJECTED
        self.decided_by = by_user
        self.decided_at = timezone.now()
        self.rejection_reason = reason
        self.save(update_fields=['status', 'decided_by', 'decided_at', 'rejection_reason', 'updated_at'])


class ShareIncreaseRequest(TenantOwnedModel):
    """
    A shareholder asking to grow their stake by contributing more capital.
    This is the ONLY path by which Shareholder.share_quantity or
    .contribution ever change after the row is first created  both stay
    read-only everywhere a shareholder can reach (their own account page,
    the withdrawal form, the dashboard) precisely because every change to
    them has to pass through here and be decided by the Company first.

    Approving a request grows SystemSettings.total_capital by exactly the
    contribution funding it, so the capital figure and every shareholder's
    percentage stay derived, never hand-edited, in the same way
    Shareholder.save() already keeps percentage in sync with contribution.
    """
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        APPROVED = 'APPROVED', 'Approved'
        REJECTED = 'REJECTED', 'Rejected'

    shareholder = models.ForeignKey(Shareholder, on_delete=models.CASCADE, related_name='share_increase_requests')
    share_quantity = models.PositiveIntegerField(help_text='Additional shares being requested.')
    contribution_amount = models.DecimalField(
        max_digits=12, decimal_places=2,
        help_text="Amount being contributed to fund this increase; added to both the shareholder's "
                  "own contribution and the company's total capital once approved.",
    )
    note = models.CharField(max_length=255, blank=True)

    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)

    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    decided_at = models.DateTimeField(blank=True, null=True)
    rejection_reason = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'billing_shareincreaserequest'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.shareholder} +{self.share_quantity} shares ({self.status})'

    def approve(self, by_user):
        """
        Main-Admin-only (enforced in the view). Order matters: total_capital
        is grown FIRST so that when the shareholder row is re-saved next,
        Shareholder.save()'s percentage calculation already divides against
        the new, larger capital figure  then every other shareholder is
        re-saved too so their percentages shrink to match, exactly like
        update_total_capital does when the Company edits the figure by hand.
        """
        from apps.core.models import SystemSettings

        if self.status != self.Status.PENDING:
            return

        self.status = self.Status.APPROVED
        self.decided_by = by_user
        self.decided_at = timezone.now()
        self.save(update_fields=['status', 'decided_by', 'decided_at', 'updated_at'])

        settings_row = SystemSettings.load()
        settings_row.total_capital = Decimal(settings_row.total_capital) + Decimal(self.contribution_amount)
        settings_row.save(update_fields=['total_capital', 'updated_at'])

        sh = self.shareholder
        sh.share_quantity = sh.share_quantity + self.share_quantity
        sh.contribution = Decimal(sh.contribution) + Decimal(self.contribution_amount)
        sh.save(update_fields=['share_quantity', 'contribution', 'percentage', 'updated_at'])

    def reject(self, by_user, reason=''):
        if self.status != self.Status.PENDING:
            return
        self.status = self.Status.REJECTED
        self.decided_by = by_user
        self.decided_at = timezone.now()
        self.rejection_reason = reason
        self.save(update_fields=['status', 'decided_by', 'decided_at', 'rejection_reason', 'updated_at'])


class EarningsPeriod(TenantOwnedModel):
    """
    One earnings/billing cycle, named after the month it starts in
    ("September earnings"). Replaces the hard-coded "1st of the calendar
    month" cutoff: the Company decides when day one starts by pressing
    Subscribe on the revenue dashboard (see core.views.subscribe_new_period),
    because the platform is paid for in 30-day cycles that rarely line up
    with the calendar.

    Exactly one period is open at a time (end_at is NULL). Subscribing
    closes it - freezing revenue, subscription cost and distributable
    profit as they were at that moment - and opens the next one.
    """
    label = models.CharField(max_length=100)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(blank=True, null=True)

    # Frozen when the period is closed; NULL while it is still open.
    revenue = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)
    subscription_cost = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    operating_expenses = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'), editable=False,
    )
    distributable_profit = models.DecimalField(max_digits=14, decimal_places=2, blank=True, null=True)

    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    paid_out_at = models.DateTimeField(blank=True, null=True)
    paid_out_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_earningsperiod'
        ordering = ['-start_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant'],
                condition=models.Q(end_at__isnull=True),
                name='one_open_earnings_period_per_tenant',
            ),
        ]

    def __str__(self):
        return self.label

    @property
    def is_open(self):
        return self.end_at is None

    @property
    def start_date(self):
        """Local calendar date day one fell on. Also the key WithdrawalRequest.period_start uses."""
        return timezone.localtime(self.start_at).date()

    @property
    def day_number(self):
        """Which day of the cycle today is (day one = the start date)."""
        return (timezone.localdate() - self.start_date).days + 1

    @staticmethod
    def default_label(start_at):
        return f'{timezone.localtime(start_at):%B} earnings'

    @classmethod
    def current(cls):
        """
        The open period. If none exists yet (first run after this feature
        ships), start one on the 1st of the current month so the numbers
        the dashboard shows today don't suddenly change.
        """
        tenant = get_current_tenant()
        tenant_id = tenant.pk if tenant is not None else 1
        period = cls.objects.filter(tenant_id=tenant_id, end_at__isnull=True).order_by('-start_at').first()
        if period:
            return period
        import datetime as _dt
        today = timezone.localdate()
        first = timezone.make_aware(_dt.datetime(today.year, today.month, 1))
        return cls.objects.create(tenant_id=tenant_id, label=cls.default_label(first), start_at=first)

    def compute_mpesa_revenue(self, until=None):
        """Successful M-Pesa revenue inside this period (never failed/pending payments)."""
        end = self.end_at or until
        qs = Payment.objects.filter(
            tenant_id=self.tenant_id,
            status=Payment.Status.SUCCESS,
            created_at__gte=self.start_at,
        )
        if end is not None:
            qs = qs.filter(created_at__lt=end)
        return qs.aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    def adjustment_total(self):
        """Sum of the Company's manual +/- corrections for this period (see EarningsAdjustment)."""
        return self.adjustments.aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    def expense_total(self):
        return self.expenses.aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    def compute_revenue(self, until=None):
        """
        The earnings figure the dashboard shows and profit is split from:
        successful M-Pesa payments PLUS any manual adjustments entered in
        the Django admin (EarningsAdjustment). With no adjustments this is
        exactly the M-Pesa total, as before.
        """
        return self.compute_mpesa_revenue(until) + self.adjustment_total()


class EarningsAdjustment(TenantOwnedModel):
    """
    A manual increase (+) or reduction (-) to one cycle's displayed M-Pesa
    earnings. The system still calculates the real total from every
    successful M-Pesa payment; this only layers a signed correction on top,
    and every one is kept with who entered it, when, and why, so the
    real figure can always be recovered. Entered in the Django admin.
    """
    period = models.ForeignKey(EarningsPeriod, on_delete=models.CASCADE, related_name='adjustments')
    amount = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text='Positive to increase this cycle\'s earnings, negative to reduce them (e.g. -500).',
    )
    note = models.CharField(max_length=255, help_text='Why this change is being made.')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_earningsadjustment'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.amount:+} - {self.note}'


class BusinessExpense(TenantOwnedModel):
    period = models.ForeignKey(EarningsPeriod, on_delete=models.PROTECT, related_name='expenses')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.CharField(max_length=255)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_businessexpense'
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='business_expense_amount_positive'),
        ]

    def clean(self):
        super().clean()
        if self.period_id and self.period.end_at is not None:
            raise ValidationError({'period': 'Expenses can only be recorded in an open earnings cycle.'})

    def __str__(self):
        return f'{self.description} - {self.amount}'


class ShareholderPayout(TenantOwnedModel):
    """
    What one shareholder is owed from one CLOSED period, frozen when the
    period was closed (percentage + earnings) so a later share increase
    can't change a cycle that's already been counted. `amount_paid` is
    what actually went out in "Pay all shareholders": earnings minus
    whatever they'd already withdrawn (or have pending) for that period.
    """
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Unpaid'
        PAID = 'PAID', 'Paid'

    period = models.ForeignKey(EarningsPeriod, on_delete=models.CASCADE, related_name='payouts')
    shareholder = models.ForeignKey(Shareholder, on_delete=models.CASCADE, related_name='payouts')
    percentage = models.DecimalField(max_digits=5, decimal_places=2)
    earnings = models.DecimalField(max_digits=12, decimal_places=2)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    paid_at = models.DateTimeField(blank=True, null=True)
    emailed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = 'billing_shareholderpayout'
        ordering = ['-percentage']
        constraints = [
            models.UniqueConstraint(fields=['period', 'shareholder'], name='uniq_payout_per_period_shareholder'),
        ]

    def __str__(self):
        return f'{self.shareholder} - {self.period} ({self.status})'


class WalletAdjustment(TenantOwnedModel):
    """
    Manual correction to the company wallet, entered by the Company only
    (e.g. "opening balance" or a subscription paid before the system
    tracked them). `amount` is signed: positive adds to the wallet,
    negative takes from it. Everything else in the wallet is derived from
    real records (see apps.core.finance), so this is the only thing that
    is ever typed in by hand.
    """
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    note = models.CharField(max_length=255)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'billing_walletadjustment'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.amount} - {self.note}'


class FUPAlert(TenantOwnedModel):
    """
    One warning per (subscription, threshold). MONITORING ONLY: creating one
    of these never touches the customer's access or speed.

    The subscription is the "billing period": it runs from activation to
    expiry, and renewals that EXTEND it share it. The unique constraint is
    what guarantees a customer is never warned twice for the same threshold
    in the same period, even if two heartbeats race.
    """
    class Threshold(models.IntegerChoices):
        APPROACHING = 70, 'Approaching FUP (70%)'
        HIGH = 85, 'High usage (85%)'
        REACHED = 100, 'FUP reached (100%)'

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name='fup_alerts')
    threshold = models.PositiveSmallIntegerField(choices=Threshold.choices)
    # Snapshot at the moment of crossing, so the alert stays meaningful if the limit is edited later.
    usage_bytes = models.BigIntegerField()
    limit_mb = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'billing_fupalert'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['subscription', 'threshold'], name='unique_fup_alert_per_period'),
        ]

    def __str__(self):
        return f'{self.subscription_id} crossed {self.threshold}%'
