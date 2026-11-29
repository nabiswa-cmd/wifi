import logging
from datetime import timedelta

import requests
from django.db import transaction
from django.test import RequestFactory
from django.utils import timezone

from apps.mikrotik.services import connect_payment_device

from . import mpesa
from .models import Payment, Subscription

logger = logging.getLogger(__name__)


def process_customer_payment(payment_id):
    now = timezone.now()
    retry_before = now - timedelta(seconds=30)
    with transaction.atomic():
        payment = Payment._base_manager.select_for_update().filter(
            pk=payment_id,
            status=Payment.Status.VERIFYING,
        ).first()
        if not payment or not payment.checkout_request_id:
            return False
        if payment.last_verification_at and payment.last_verification_at > retry_before:
            return False
        payment.last_verification_at = now
        payment.verification_attempts += 1
        payment.save(update_fields=[
            'last_verification_at', 'verification_attempts', 'updated_at',
        ])
        checkout_request_id = payment.checkout_request_id

    try:
        result = mpesa.stk_query(checkout_request_id)
    except (mpesa.MpesaError, requests.RequestException):
        logger.exception('Daraja query failed for customer payment %s', payment_id)
        return False

    if (
        str(result.get('ResponseCode')) != '0'
        or result.get('CheckoutRequestID') != checkout_request_id
    ):
        logger.warning('Daraja query response did not match customer payment %s', payment_id)
        return False

    with transaction.atomic():
        payment = Payment._base_manager.select_for_update().get(pk=payment_id)
        if payment.status != Payment.Status.VERIFYING:
            return False

        if str(result.get('ResultCode')) != '0':
            payment.status = (
                Payment.Status.CANCELLED
                if str(result.get('ResultCode')) == '1032'
                else Payment.Status.FAILED
            )
            payment.mpesa_receipt_number = None
            payment.save(update_fields=['status', 'mpesa_receipt_number', 'updated_at'])
            return True

        if not payment.mpesa_receipt_number:
            logger.error('Verified customer payment %s has no callback receipt', payment_id)
            return False

        payment.mark_success(
            receipt=payment.mpesa_receipt_number,
            transaction_time=payment.transaction_timestamp,
            raw_payload=payment.raw_callback_payload or {},
        )
        Subscription.activate_from_payment(payment.customer, payment.package, payment)
        try:
            from apps.loyalty.services import award_for_payment
            award_for_payment(payment)
        except Exception:  # noqa: BLE001 - loyalty must not undo confirmed payment
            logger.exception('Loyalty points could not be awarded for payment %s', payment.pk)
        transaction.on_commit(lambda: provision_customer_payment(payment.pk))

    return True


def provision_customer_payment(payment_id):
    payment = Payment._base_manager.filter(
        pk=payment_id,
        status=Payment.Status.SUCCESS,
    ).first()
    if not payment:
        return

    request = RequestFactory().get(
        '/billing/payment/status/',
        {'mac': payment.mac_address},
    )
    warning = connect_payment_device(request, payment)
    if warning:
        logger.warning('Payment %s was confirmed but router provisioning reported: %s', payment_id, warning)

