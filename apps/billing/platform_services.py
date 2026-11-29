import calendar
import logging
import smtplib
from datetime import timedelta
from decimal import Decimal

import requests
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.tenants.models import Tenant, TenantMembership

from . import mpesa
from .models import (
    PlatformBillingNotice,
    PlatformInvoice,
    PlatformPayment,
    PlatformPlan,
    TenantSubscription,
)

logger = logging.getLogger(__name__)

TRIAL_DURATION = timedelta(days=1)
ACTIVE_SUBSCRIPTION_STATUSES = (
    TenantSubscription.Status.TRIAL,
    TenantSubscription.Status.ACTIVE,
    TenantSubscription.Status.PAST_DUE,
)


def start_trial_subscription(tenant, now=None):
    now = now or timezone.now()
    trial_end = now + TRIAL_DURATION
    plan = PlatformPlan.objects.get(code='trial', is_trial=True, is_active=True)
    subscription, created = TenantSubscription.objects.get_or_create(
        tenant=tenant,
        defaults={
            'plan': plan,
            'status': TenantSubscription.Status.TRIAL,
            'current_period_start': now,
            'current_period_end': trial_end,
        },
    )
    if not created:
        return subscription

    tenant.trial_ends_at = trial_end
    tenant.save(update_fields=['trial_ends_at', 'updated_at'])
    return subscription


def add_months(value, months):
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def create_or_reuse_platform_invoice(subscription, plan, now=None):
    now = now or timezone.now()
    if plan.is_trial or not plan.is_active:
        raise ValueError('Choose an active paid plan.')
    if plan.currency != 'KES':
        raise ValueError('Platform subscription payments currently support KES only.')
    if plan.price <= Decimal('0') or plan.price != plan.price.to_integral_value():
        raise ValueError('The selected plan price must be a positive whole number of KES.')

    with transaction.atomic():
        locked_subscription = TenantSubscription.objects.select_for_update().get(pk=subscription.pk)
        pending_invoice = PlatformInvoice.objects.filter(
            subscription=locked_subscription,
            status=PlatformInvoice.Status.PENDING,
        ).order_by('-created_at').first()
        if pending_invoice:
            active_payment_exists = pending_invoice.payments.filter(
                status__in=[PlatformPayment.Status.PENDING, PlatformPayment.Status.VERIFYING],
            ).exists()
            if active_payment_exists:
                if (
                    pending_invoice.plan_id == plan.pk
                    and pending_invoice.amount == plan.price
                    and pending_invoice.currency == plan.currency
                ):
                    return pending_invoice
                raise ValueError(
                    'A payment request is already in progress for another subscription option.'
                )
            if (
                pending_invoice.plan_id == plan.pk
                and pending_invoice.amount == plan.price
                and pending_invoice.currency == plan.currency
            ):
                return pending_invoice
            pending_invoice.status = PlatformInvoice.Status.VOID
            pending_invoice.save(update_fields=['status'])

        period_start = locked_subscription.current_period_end
        if period_start is None or period_start < now:
            period_start = now
        period_end = add_months(period_start, plan.interval_months)
        key = f'{locked_subscription.pk}:{plan.pk}:{period_start.isoformat()}:{period_end.isoformat()}'
        return PlatformInvoice.objects.create(
            tenant_id=locked_subscription.tenant_id,
            subscription=locked_subscription,
            plan=plan,
            idempotency_key=key,
            period_start=period_start,
            period_end=period_end,
            amount=plan.price,
            currency=plan.currency,
            due_at=now,
        )


def _platform_notice_emails(tenant_id):
    return TenantMembership.objects.filter(
        tenant_id=tenant_id,
        is_active=True,
        role__name__in=['ADMIN', 'SUPER_ADMIN'],
    ).exclude(user__email='').values_list('user__email', flat=True).distinct()


def _queue_notice(subscription, kind):
    if not subscription.current_period_end:
        return
    for email in _platform_notice_emails(subscription.tenant_id):
        idempotency_key = (
            f'{subscription.pk}:{subscription.current_period_end.isoformat()}:'
            f'{kind}:{email.lower()}'
        )
        PlatformBillingNotice.objects.get_or_create(
            idempotency_key=idempotency_key,
            defaults={
                'subscription': subscription,
                'kind': kind,
                'email': email,
            },
        )


def process_subscription_lifecycle(now=None):
    now = now or timezone.now()
    subscription_ids = TenantSubscription.objects.filter(
        status__in=ACTIVE_SUBSCRIPTION_STATUSES,
        current_period_end__isnull=False,
    ).values_list('pk', flat=True)

    for subscription_id in subscription_ids.iterator():
        with transaction.atomic():
            subscription = TenantSubscription.objects.select_for_update().get(pk=subscription_id)
            if subscription.status not in ACTIVE_SUBSCRIPTION_STATUSES:
                continue
            period_end = subscription.current_period_end
            if period_end <= now:
                subscription.status = TenantSubscription.Status.SUSPENDED
                subscription.save(update_fields=['status', 'updated_at'])
                Tenant.objects.filter(
                    pk=subscription.tenant_id,
                    status__in=[Tenant.Status.TRIAL, Tenant.Status.ACTIVE],
                ).update(status=Tenant.Status.SUSPENDED, updated_at=now)
                kind = 'trial-expired' if subscription.plan and subscription.plan.is_trial else 'expired'
                _queue_notice(subscription, kind)
                continue

            remaining = period_end - now
            if subscription.plan and subscription.plan.is_trial:
                reminders = (
                    (timedelta(hours=12), 'trial-12h'),
                    (timedelta(hours=1), 'trial-1h'),
                )
            else:
                reminders = (
                    (timedelta(days=3), 'due-3d'),
                    (timedelta(days=1), 'due-1d'),
                )
            for lead_time, kind in reminders:
                if remaining <= lead_time:
                    _queue_notice(subscription, kind)


def dispatch_platform_billing_notices(now=None):
    now = now or timezone.now()
    retry_before = now - timedelta(hours=1)
    notices = PlatformBillingNotice.objects.filter(
        status=PlatformBillingNotice.Status.PENDING,
        attempt_count__lt=5,
    ).filter(Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lte=retry_before))
    for notice_id in notices.values_list('pk', flat=True).iterator():
        with transaction.atomic():
            notice = PlatformBillingNotice.objects.select_for_update().select_related(
                'subscription__tenant',
            ).get(pk=notice_id)
            if notice.status != PlatformBillingNotice.Status.PENDING or notice.attempt_count >= 5:
                continue
            if notice.last_attempt_at and notice.last_attempt_at > retry_before:
                continue
            notice.attempt_count += 1
            notice.last_attempt_at = now
            notice.save(update_fields=['attempt_count', 'last_attempt_at'])

        tenant = notice.subscription.tenant
        billing_path = reverse('core:platform_billing')
        domain = tenant.primary_domain
        if not domain and settings.PLATFORM_BASE_DOMAIN:
            domain = f'{tenant.slug}.{settings.PLATFORM_BASE_DOMAIN}'
        billing_url = f'https://{domain}{billing_path}' if domain else billing_path
        subject, body = _notice_content(notice.kind, tenant.name, billing_url)
        email = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[notice.email],
        )
        try:
            sent_count = email.send(fail_silently=False)
            if sent_count != 1:
                raise OSError('The email backend did not accept the platform billing notice.')
        except (OSError, smtplib.SMTPException):
            logger.exception(
                'Could not send platform billing notice %s for tenant %s',
                notice.pk,
                tenant.pk,
            )
            if notice.attempt_count >= 5:
                PlatformBillingNotice.objects.filter(pk=notice.pk).update(
                    status=PlatformBillingNotice.Status.FAILED,
                )
            continue

        PlatformBillingNotice.objects.filter(pk=notice.pk).update(
            status=PlatformBillingNotice.Status.SENT,
            sent_at=now,
        )


def _notice_content(kind, tenant_name, billing_url):
    notices = {
        'trial-12h': (
            'Your LOGIC ISP trial ends in 12 hours',
            f'{tenant_name}: your one-day trial ends in about 12 hours. '
            f'Choose a plan or review billing at {billing_url}',
        ),
        'trial-1h': (
            'Your LOGIC ISP trial ends in 1 hour',
            f'{tenant_name}: your one-day trial ends in about 1 hour. '
            f'Choose a plan or review billing at {billing_url}',
        ),
        'trial-expired': (
            'Your LOGIC ISP trial has ended',
            f'{tenant_name}: the trial has ended and new customer access is paused. '
            f'Reactivate service by choosing a plan at {billing_url}',
        ),
        'due-3d': (
            'Your LOGIC ISP subscription is due in 3 days',
            f'{tenant_name}: your subscription period ends in 3 days. '
            f'Review renewal options at {billing_url}',
        ),
        'due-1d': (
            'Your LOGIC ISP subscription is due in 1 day',
            f'{tenant_name}: your subscription period ends in 1 day. '
            f'Review renewal options at {billing_url}',
        ),
        'expired': (
            'Your LOGIC ISP subscription has expired',
            f'{tenant_name}: the subscription period has ended and new customer access is paused. '
            f'Reactivate service by choosing a plan at {billing_url}',
        ),
    }
    try:
        return notices[kind]
    except KeyError:
        raise ValueError(f'Unsupported platform billing notice kind: {kind}') from None


def _reject_platform_payment(payment, reason):
    payment.status = PlatformPayment.Status.REJECTED
    payment.rejection_reason = reason
    payment.save(update_fields=['status', 'rejection_reason', 'updated_at'])


def verify_platform_payment(payment_id, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        payment = PlatformPayment.objects.select_for_update().get(pk=payment_id)
        if payment.status != PlatformPayment.Status.VERIFYING:
            return False
        payment.last_verification_at = now
        payment.verification_attempts += 1
        payment.save(update_fields=['last_verification_at', 'verification_attempts', 'updated_at'])
        checkout_request_id = payment.checkout_request_id

    try:
        result = mpesa.stk_query(checkout_request_id)
    except (mpesa.MpesaError, requests.RequestException):
        logger.exception('Daraja query failed for platform payment %s', payment_id)
        return False

    if (
        str(result.get('ResponseCode')) != '0'
        or str(result.get('ResultCode')) != '0'
        or result.get('CheckoutRequestID') != checkout_request_id
    ):
        return False

    with transaction.atomic():
        payment = PlatformPayment.objects.select_for_update().select_related(
            'invoice__subscription',
        ).get(pk=payment_id)
        if payment.status != PlatformPayment.Status.VERIFYING:
            return payment.status == PlatformPayment.Status.PAID
        if (
            payment.callback_amount != payment.amount
            or payment.invoice.amount != payment.amount
            or not payment.mpesa_receipt_number
        ):
            _reject_platform_payment(payment, 'Daraja callback details did not match the invoice.')
            return False
        if payment.invoice.status == PlatformInvoice.Status.PAID:
            _reject_platform_payment(payment, 'The invoice was already paid by another payment.')
            return False

        payment.status = PlatformPayment.Status.PAID
        payment.verified_at = now
        payment.save(update_fields=['status', 'verified_at', 'updated_at'])
        invoice = payment.invoice
        invoice.status = PlatformInvoice.Status.PAID
        invoice.paid_at = now
        invoice.save(update_fields=['status', 'paid_at'])

        subscription = invoice.subscription
        subscription.plan = invoice.plan
        subscription.status = TenantSubscription.Status.ACTIVE
        subscription.current_period_start = invoice.period_start
        subscription.current_period_end = invoice.period_end
        subscription.save(update_fields=[
            'plan', 'status', 'current_period_start', 'current_period_end', 'updated_at',
        ])
        Tenant.objects.filter(pk=invoice.tenant_id).update(
            status=Tenant.Status.ACTIVE,
            trial_ends_at=None,
            updated_at=now,
        )
        return True


def reconcile_platform_payments(now=None):
    now = now or timezone.now()
    verified = 0
    payment_ids = PlatformPayment.objects.filter(
        status=PlatformPayment.Status.VERIFYING,
    ).filter(
        Q(last_verification_at__isnull=True)
        | Q(last_verification_at__lte=now - timedelta(minutes=1))
    ).values_list('pk', flat=True)
    for payment_id in payment_ids.iterator():
        verified += verify_platform_payment(payment_id, now=now)
    return verified


def process_platform_billing(now=None):
    now = now or timezone.now()
    verified = reconcile_platform_payments(now=now)
    process_subscription_lifecycle(now=now)
    dispatch_platform_billing_notices(now=now)
    return verified
