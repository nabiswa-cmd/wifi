import json
import logging
from decimal import Decimal, InvalidOperation

import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.accounts.models import Role
from apps.billing import mpesa
from apps.billing.models import (
    PlatformInvoice,
    PlatformPayment,
    PlatformPlan,
    TenantSubscription,
)
from apps.billing.platform_services import create_or_reuse_platform_invoice
from apps.billing.utils import normalize_phone_number

logger = logging.getLogger(__name__)


def _can_manage_platform_subscription(request):
    membership = getattr(request, 'tenant_membership', None)
    return bool(
        getattr(request.user, 'is_staff_account', False)
        and membership
        and membership.role.name in (Role.RoleName.ADMIN, Role.RoleName.SUPER_ADMIN)
    )


@login_required
def tenant_subscription_portal(request):
    if not _can_manage_platform_subscription(request):
        return HttpResponseForbidden('Only this business owner or administrator can manage billing.')

    subscription = TenantSubscription.objects.filter(
        tenant=request.tenant,
    ).select_related('plan').first()
    plans = [
        plan for plan in PlatformPlan.objects.filter(
            is_active=True,
            is_trial=False,
            currency='KES',
        ).order_by('price', 'name')
        if plan.price > 0 and plan.price == plan.price.to_integral_value()
    ]
    invoices = PlatformInvoice.objects.filter(
        tenant=request.tenant,
    ).select_related('plan').prefetch_related('payments')[:20]
    return render(request, 'billing/platform_subscription.html', {
        'subscription': subscription,
        'plans': plans,
        'invoices': invoices,
    })


@login_required
@require_POST
def checkout_platform_plan(request, plan_id):
    if not _can_manage_platform_subscription(request):
        return HttpResponseForbidden('Only this business owner or administrator can manage billing.')

    plan = get_object_or_404(
        PlatformPlan,
        pk=plan_id,
        is_active=True,
        is_trial=False,
    )
    phone_number = normalize_phone_number(request.POST.get('phone_number', '').strip())
    if not phone_number:
        messages.error(request, 'Enter a valid M-Pesa number, such as 0712345678.')
        return redirect('core:platform_billing')

    subscription = TenantSubscription.objects.filter(tenant=request.tenant).first()
    if subscription is None:
        messages.error(request, 'Billing is not set up for this business yet. Contact platform support.')
        return redirect('core:platform_billing')

    try:
        invoice = create_or_reuse_platform_invoice(subscription, plan)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('core:platform_billing')

    with transaction.atomic():
        invoice = PlatformInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status != PlatformInvoice.Status.PENDING:
            messages.info(request, 'This invoice has already been paid.')
            return redirect('core:platform_billing')
        pending_payment = invoice.payments.filter(
            status__in=[PlatformPayment.Status.PENDING, PlatformPayment.Status.VERIFYING],
        ).first()
        if pending_payment:
            messages.info(request, 'A payment request for this invoice is already being processed.')
            return redirect('core:platform_billing')
        payment = PlatformPayment.objects.create(
            invoice=invoice,
            phone_number=phone_number,
            amount=invoice.amount,
        )

    callback_url = request.build_absolute_uri(reverse('billing:platform_mpesa_callback'))
    try:
        response = mpesa.stk_push(
            phone_number=phone_number,
            amount=payment.amount,
            account_reference=invoice.invoice_number,
            transaction_desc=f'{plan.name} subscription',
            callback_url=callback_url,
        )
    except (mpesa.MpesaError, requests.RequestException):
        logger.exception('Platform subscription STK push failed for invoice %s', invoice.pk)
        payment.status = PlatformPayment.Status.FAILED
        payment.save(update_fields=['status', 'updated_at'])
        messages.error(request, 'M-Pesa could not start the payment request. Please try again.')
        return redirect('core:platform_billing')

    checkout_request_id = response.get('CheckoutRequestID')
    if not checkout_request_id:
        payment.status = PlatformPayment.Status.FAILED
        payment.save(update_fields=['status', 'updated_at'])
        messages.error(request, 'M-Pesa did not return a checkout reference. Please try again.')
        return redirect('core:platform_billing')

    payment.checkout_request_id = checkout_request_id
    payment.merchant_request_id = response.get('MerchantRequestID', '')
    payment.save(update_fields=[
        'checkout_request_id', 'merchant_request_id', 'updated_at',
    ])
    messages.success(
        request,
        'Payment prompt sent. Your subscription changes only after Daraja confirms payment.',
    )
    return redirect('core:platform_billing')


@csrf_exempt
@require_POST
def platform_mpesa_callback(request):
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)

    if not isinstance(body, dict):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)
    body_wrapper = body.get('Body')
    if not isinstance(body_wrapper, dict):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)
    callback = body_wrapper.get('stkCallback')
    if not isinstance(callback, dict):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid callback'}, status=400)
    checkout_request_id = callback.get('CheckoutRequestID')
    if not checkout_request_id:
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Missing checkout reference'}, status=400)

    with transaction.atomic():
        payment = PlatformPayment.objects.select_for_update().select_related(
            'invoice',
        ).filter(checkout_request_id=checkout_request_id).first()
        if payment is None:
            logger.warning('Platform callback received for an unknown checkout reference.')
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})
        if payment.status not in (PlatformPayment.Status.PENDING, PlatformPayment.Status.VERIFYING):
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Already processed'})
        if payment.status == PlatformPayment.Status.VERIFYING:
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Awaiting verification'})

        result_code = callback.get('ResultCode')
        payment.callback_result_code = str(result_code)[:16]
        payment.raw_callback_payload = body
        if str(result_code) != '0':
            payment.status = PlatformPayment.Status.FAILED
            payment.save(update_fields=[
                'callback_result_code', 'raw_callback_payload', 'status', 'updated_at',
            ])
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        callback_metadata = callback.get('CallbackMetadata')
        items = callback_metadata.get('Item', []) if isinstance(callback_metadata, dict) else []
        if not isinstance(items, list):
            items = []
        metadata = {
            item.get('Name'): item.get('Value')
            for item in items
            if isinstance(item, dict) and item.get('Name')
        }
        try:
            callback_amount = Decimal(str(metadata.get('Amount')))
        except (InvalidOperation, TypeError, ValueError):
            callback_amount = None
        receipt = str(metadata.get('MpesaReceiptNumber') or '').strip()
        payment.callback_amount = callback_amount
        if (
            callback_amount != payment.amount
            or callback_amount != payment.invoice.amount
            or not receipt
        ):
            payment.status = PlatformPayment.Status.REJECTED
            payment.rejection_reason = 'Daraja callback amount or receipt did not match the invoice.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'raw_callback_payload',
                'status', 'rejection_reason', 'updated_at',
            ])
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        if PlatformPayment.objects.exclude(pk=payment.pk).filter(
            mpesa_receipt_number=receipt,
        ).exists():
            payment.status = PlatformPayment.Status.REJECTED
            payment.rejection_reason = 'The M-Pesa receipt was already used.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'raw_callback_payload',
                'status', 'rejection_reason', 'updated_at',
            ])
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        payment.mpesa_receipt_number = receipt
        payment.status = PlatformPayment.Status.VERIFYING
        try:
            with transaction.atomic():
                payment.save(update_fields=[
                    'callback_result_code', 'callback_amount', 'mpesa_receipt_number',
                    'raw_callback_payload', 'status', 'updated_at',
                ])
        except IntegrityError:
            payment.mpesa_receipt_number = None
            payment.status = PlatformPayment.Status.REJECTED
            payment.rejection_reason = 'The M-Pesa receipt was already used.'
            payment.save(update_fields=[
                'callback_result_code', 'callback_amount', 'raw_callback_payload',
                'status', 'rejection_reason', 'updated_at',
            ])

    return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})
