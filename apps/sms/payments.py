import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

import requests
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.billing import mpesa
from apps.billing.models import Payment, PlatformPayment
from apps.tenants.models import Tenant

from .models import SmsFeaturePayment

logger = logging.getLogger(__name__)

ACTIVATION_DURATION = timedelta(hours=24)
VERIFY_RETRY_AFTER = timedelta(seconds=30)


def create_activation_payment(tenant, phone_number, amount, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=tenant.pk)
        if SmsFeaturePayment._base_manager.filter(
            tenant=tenant,
            status=SmsFeaturePayment.Status.PAID,
            activated_until__gt=now,
        ).exists():
            raise ValueError('SMS is already active. You can activate it again after it expires.')
        if SmsFeaturePayment._base_manager.filter(
            tenant=tenant,
            status__in=[SmsFeaturePayment.Status.PENDING, SmsFeaturePayment.Status.VERIFYING],
        ).exists():
            raise ValueError('An SMS activation payment is already being processed.')
        try:
            return SmsFeaturePayment._base_manager.create(
                tenant=tenant,
                phone_number=phone_number,
                amount=amount,
            )
        except IntegrityError:
            raise ValueError('An SMS activation payment is already being processed.') from None


def record_activation_callback(body):
    if not isinstance(body, dict):
        return 'Invalid payload'
    body_wrapper = body.get('Body')
    if not isinstance(body_wrapper, dict):
        return 'Invalid payload'
    callback = body_wrapper.get('stkCallback')
    if not isinstance(callback, dict):
        return 'Invalid callback'
    checkout_request_id = callback.get('CheckoutRequestID')
    if not checkout_request_id:
        return 'Missing checkout reference'

    with transaction.atomic():
        payment = SmsFeaturePayment._base_manager.select_for_update().filter(
            checkout_request_id=checkout_request_id,
        ).first()
        if payment is None:
            logger.warning('SMS activation callback received for an unknown checkout reference.')
            return None
        if payment.status not in (SmsFeaturePayment.Status.PENDING, SmsFeaturePayment.Status.VERIFYING):
            return None
        if payment.status == SmsFeaturePayment.Status.VERIFYING:
            return None

        result_code = callback.get('ResultCode')
        payment.callback_result_code = str(result_code)[:16]
        if str(result_code) != '0':
            payment.status = SmsFeaturePayment.Status.FAILED
            payment.save(update_fields=['callback_result_code', 'status', 'updated_at'])
            return None

        metadata = callback.get('CallbackMetadata')
        items = metadata.get('Item', []) if isinstance(metadata, dict) else []
        if not isinstance(items, list):
            items = []
        values = {
            item.get('Name'): item.get('Value')
            for item in items
            if isinstance(item, dict) and item.get('Name')
        }
        try:
            callback_amount = Decimal(str(values.get('Amount')))
        except (InvalidOperation, TypeError, ValueError):
            callback_amount = None
        receipt = str(values.get('MpesaReceiptNumber') or '').strip()
        payment.callback_amount = callback_amount
        if callback_amount != payment.amount or not receipt or len(receipt) > 32:
            payment.status = SmsFeaturePayment.Status.REJECTED
            payment.rejection_reason = 'Daraja callback amount or receipt did not match the activation fee.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'status',
                'rejection_reason', 'updated_at',
            ])
            return None
        if _receipt_used_elsewhere(receipt, payment.pk):
            payment.status = SmsFeaturePayment.Status.REJECTED
            payment.rejection_reason = 'The M-Pesa receipt was already used.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'status',
                'rejection_reason', 'updated_at',
            ])
            return None

        payment.mpesa_receipt_number = receipt
        payment.status = SmsFeaturePayment.Status.VERIFYING
        try:
            with transaction.atomic():
                payment.save(update_fields=[
                    'callback_result_code', 'callback_amount', 'mpesa_receipt_number',
                    'status', 'updated_at',
                ])
        except IntegrityError:
            payment.mpesa_receipt_number = None
            payment.status = SmsFeaturePayment.Status.REJECTED
            payment.rejection_reason = 'The M-Pesa receipt was already used.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'status',
                'rejection_reason', 'updated_at',
            ])
    return None


def _receipt_used_elsewhere(receipt, payment_id):
    return (
        Payment._base_manager.filter(mpesa_receipt_number=receipt).exists()
        or PlatformPayment.objects.filter(mpesa_receipt_number=receipt).exists()
        or SmsFeaturePayment._base_manager.exclude(pk=payment_id).filter(
            mpesa_receipt_number=receipt,
        ).exists()
    )


def verify_activation_payment(payment_id, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        payment = SmsFeaturePayment._base_manager.select_for_update().get(pk=payment_id)
        if payment.status != SmsFeaturePayment.Status.VERIFYING:
            return payment.status == SmsFeaturePayment.Status.PAID
        payment.last_verification_at = now
        payment.verification_attempts += 1
        payment.save(update_fields=[
            'last_verification_at', 'verification_attempts', 'updated_at',
        ])
        checkout_request_id = payment.checkout_request_id

    try:
        result = mpesa.stk_query(checkout_request_id)
    except (mpesa.MpesaError, requests.RequestException):
        logger.exception('Daraja query failed for SMS activation payment %s', payment_id)
        return False

    if (
        str(result.get('ResponseCode')) != '0'
        or str(result.get('ResultCode')) != '0'
        or result.get('CheckoutRequestID') != checkout_request_id
    ):
        return False

    with transaction.atomic():
        payment = SmsFeaturePayment._base_manager.select_for_update().get(pk=payment_id)
        if payment.status != SmsFeaturePayment.Status.VERIFYING:
            return payment.status == SmsFeaturePayment.Status.PAID
        if payment.callback_amount != payment.amount or not payment.mpesa_receipt_number:
            payment.status = SmsFeaturePayment.Status.REJECTED
            payment.rejection_reason = 'Daraja callback details did not match the activation fee.'
            payment.save(update_fields=['status', 'rejection_reason', 'updated_at'])
            return False
        if _receipt_used_elsewhere(payment.mpesa_receipt_number, payment.pk):
            payment.status = SmsFeaturePayment.Status.REJECTED
            payment.rejection_reason = 'The M-Pesa receipt was already used.'
            payment.save(update_fields=['status', 'rejection_reason', 'updated_at'])
            return False
        payment.status = SmsFeaturePayment.Status.PAID
        payment.verified_at = now
        payment.activated_until = now + ACTIVATION_DURATION
        payment.save(update_fields=[
            'status', 'verified_at', 'activated_until', 'updated_at',
        ])
        return True


def reconcile_activation_payments(now=None):
    now = now or timezone.now()
    retry_before = now - VERIFY_RETRY_AFTER
    payment_ids = SmsFeaturePayment._base_manager.filter(
        status=SmsFeaturePayment.Status.VERIFYING,
    ).filter(
        Q(last_verification_at__isnull=True)
        | Q(last_verification_at__lte=retry_before),
    ).values_list('pk', flat=True)
    verified = 0
    for payment_id in payment_ids.iterator():
        verified += verify_activation_payment(payment_id, now=now)
    return verified
