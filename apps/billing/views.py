"""
Customer-facing purchase flow (Section 9/10/11) and the Daraja callback
(Section 10/32).

`initiate_purchase` creates a PENDING Payment, then actually calls Daraja
via `_trigger_stk_push`. Only the background verifier may activate a payment,
after checking the callback against Daraja's STK Query response.
"""
import datetime
import hashlib
import json
import logging
import re
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from django.contrib import messages
from django.urls import reverse

from apps.customers.models import Customer
from apps.packages.models import InternetPackage
from apps.core.rate_limits import is_rate_limited, rate_limited_json
from apps.mikrotik.services import (
    RadiusBackend, connect_payment_device, get_mikrotik_service, latest_bypass_job,
)
from apps.mikrotik.models import InternetSession, MikroTikJob
from apps.mikrotik.credentials import pppoe_credentials, token_matches
from .models import Payment, PaymentCallbackAudit, Subscription
from .utils import normalize_phone_number, extract_mpesa_code
from . import mpesa

logger = logging.getLogger(__name__)


def _trigger_stk_push(payment: Payment, callback_url=None):
    """
    Calls Daraja for real. On failure this marks the payment FAILED
    immediately (rather than leaving it PENDING forever) so the customer
    isn't stuck watching a spinner for a request that was never sent.
    """
    try:
        data = mpesa.stk_push(
            phone_number=payment.phone_number,
            amount=payment.amount,
             account_reference=f'WIFI-{payment.id}',
            transaction_desc=f'{payment.package.name} WiFi',
            callback_url=callback_url,
        )
    except mpesa.MpesaError as exc:
        logger.error('STK push failed for payment %s: %s', payment.id, exc)
        payment.status = Payment.Status.FAILED
        payment.save(update_fields=['status', 'updated_at'])
        return

    payment.checkout_request_id = data.get('CheckoutRequestID')
    payment.merchant_request_id = data.get('MerchantRequestID')
    payment.save(update_fields=['checkout_request_id', 'merchant_request_id', 'updated_at'])


def _is_ajax(request):
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


@require_POST
def initiate_purchase(request, package_id):
    if is_rate_limited(request, 'stk-ip', 120, 3600):
        return rate_limited_json('Too many payment attempts. Try again later.', 3600)
    package = get_object_or_404(InternetPackage, pk=package_id, is_active=True)
    raw_phone = request.POST.get('phone_number', '').strip()
    ajax = _is_ajax(request)

    # Accepts 0712345678, 0712 345 678, +254712345678, 254712345678,
    # 712345678, etc.  normalized once here so every downstream table
    # (Customer, Payment) and the Daraja call all use the same
    # 254XXXXXXXXX format regardless of how the customer typed it.
    phone_number = normalize_phone_number(raw_phone)
    if not phone_number:
        error = 'Enter a valid Safaricom number, e.g. 0712345678.'
        if ajax:
            return JsonResponse({'error': error}, status=400)
        return render(request, 'customers/landing.html', {
            'packages': InternetPackage.objects.filter(is_active=True).order_by('display_order'),
            'error': error,
        })
    if is_rate_limited(request, 'stk-phone', 5, 600, subject=phone_number):
        return rate_limited_json('Too many payment attempts for this number. Try again later.', 600)

    full_name = request.POST.get('full_name', '').strip() or phone_number
    raw_mac = request.POST.get('mac', '').strip().upper().replace('-', ':')
    mac_address = raw_mac if re.fullmatch(r'([0-9A-F]{2}:){5}[0-9A-F]{2}', raw_mac) else ''

    # Never take money for access that cannot be delivered.
    from apps.mikrotik.services import package_delivery_problem
    problem = package_delivery_problem(package, mac_address)
    if problem:
        error = (
            'This package cannot be connected to the Wi-Fi yet. You have not been charged. '
            'Please contact the business.'
            if problem == 'not_mapped' else
            "We couldn't detect your device. Please connect to the Wi-Fi network and open this "
            'page from the hotspot login screen. You have not been charged.'
        )
        if ajax:
            return JsonResponse({'error': error}, status=409)
        return render(request, 'customers/landing.html', {
            'packages': InternetPackage.objects.filter(is_active=True).order_by('display_order'),
            'error': error,
        })

    customer, _ = Customer.objects.get_or_create(
        phone_number=phone_number,
        defaults={'full_name': full_name},
    )

    payment = Payment.objects.create(
        customer=customer, package=package, phone_number=phone_number, amount=package.price,
        mac_address=mac_address, status=Payment.Status.PENDING,
    )
    profile = getattr(package, 'mikrotik_profile', None)
    access_token = None
    if profile and profile.service_type == profile.ServiceType.PPPOE:
        access_token = payment.issue_access_token()
        payment.save(update_fields=['access_token_hash', 'updated_at'])
        request.session[f'payment_status_token_{payment.pk}'] = access_token
    callback_url = None
    if settings.PLATFORM_BASE_DOMAIN:
        callback_url = request.build_absolute_uri(reverse('mpesa_callback'))
    _trigger_stk_push(payment, callback_url=callback_url)
    payment.refresh_from_db()

    if ajax:
        if payment.status == Payment.Status.FAILED:
            return JsonResponse({'error': 'Could not reach M-Pesa. Please try again.'}, status=502)
        # The modal on the landing page takes it from here via
        # /billing/payment/<id>/status/  no redirect, no new page load.
        response_data = {'payment_id': payment.id, 'status': payment.status}
        if access_token:
            response_data['access_token'] = access_token
        return JsonResponse(response_data)

    return redirect('billing:payment_waiting', payment_id=payment.id)


def payment_waiting(request, payment_id):
    """Fallback page for non-JS clients only  the primary flow never
    navigates here (see landing.html's modal)."""
    payment = get_object_or_404(Payment, pk=payment_id)
    return render(request, 'customers/payment_waiting.html', {
        'payment': payment,
        'access_token': request.session.get(f'payment_status_token_{payment.pk}', ''),
    })


def payment_status(request, payment_id):
    """Return payment and connection state without changing router state."""
    if is_rate_limited(request, 'payment-status', 90, 60, subject=str(payment_id)):
        return rate_limited_json('Too many status requests. Try again shortly.', 60)
    payment = get_object_or_404(Payment, pk=payment_id)
    profile = getattr(payment.package, 'mikrotik_profile', None)
    is_pppoe = bool(profile and profile.service_type == profile.ServiceType.PPPOE)
    if is_pppoe:
        supplied_token = request.headers.get('Authorization', '')
        if supplied_token.startswith('Bearer '):
            supplied_token = supplied_token[7:].strip()
        if not token_matches(supplied_token, payment.access_token_hash):
            return JsonResponse({'detail': 'A valid payment access token is required.'}, status=403)

    response = {'status': payment.status, 'receipt': payment.mpesa_receipt_number}
    if is_pppoe:
        response.update({'access_type': 'PPPOE', 'credentials_ready': False, 'connected': False})

    if payment.status == Payment.Status.SUCCESS:
        # payment.subscription only exists when THIS payment created a
        # brand-new Subscription row. Under the default EXTEND renewal
        # behavior (Subscription.activate_from_payment), a repeat
        # purchase reuses the customer's existing subscription and only
        # bumps its expiry_time  it never re-points the OneToOne back to
        # this new payment. Without this fallback, every renewal payment
        # would succeed on M-Pesa but silently never enqueue a MikroTik
        # job, because this whole block would just be skipped.
        subscription = getattr(payment, 'subscription', None) or Subscription.objects.filter(
            customer=payment.customer,
            package=payment.package,
            status=Subscription.Status.ACTIVE,
            expiry_time__gt=timezone.now(),
        ).order_by('-expiry_time').first()
        if subscription:
            if is_pppoe:
                username, password = pppoe_credentials(subscription)
                router = profile.router
                if isinstance(get_mikrotik_service(router), RadiusBackend):
                    from apps.mikrotik.radius import (
                        has_recent_radius_session, pppoe_radius_account_ready,
                    )
                    credentials_ready = pppoe_radius_account_ready(subscription, router, username)
                    connected = has_recent_radius_session(subscription, router, username)
                    response.update({
                        'access_type': 'PPPOE',
                        'credentials_ready': credentials_ready,
                        'connected': connected,
                    })
                    if credentials_ready:
                        response.update({'pppoe_username': username, 'pppoe_password': password})
                    return JsonResponse(response)
                latest_job = MikroTikJob.objects.filter(
                    router=router,
                    job_type=MikroTikJob.JobType.CREATE_PPPOE_SECRET,
                    payload__username=username,
                ).order_by('-created_at').first()
                credentials_ready = bool(latest_job and latest_job.status == MikroTikJob.Status.DONE)
                connected = credentials_ready and any(
                    session.get('username') == username
                    and session.get('service_type') == 'PPPOE'
                    for session in (router.cached_active_sessions or [])
                )
                response.update({
                    'access_type': 'PPPOE',
                    'credentials_ready': credentials_ready,
                    'connected': connected,
                })
                if credentials_ready:
                    response.update({'pppoe_username': username, 'pppoe_password': password})
                if latest_job and latest_job.status == MikroTikJob.Status.FAILED:
                    response['warning'] = latest_job.result_detail or 'The router could not create the PPPoE account.'
                return JsonResponse(response)

            mac_address = payment.mac_address.upper().replace('-', ':')
            mikrotik_profile = getattr(subscription.package, 'mikrotik_profile', None)
            router = (
                mikrotik_profile.router
                if mikrotik_profile
                and mikrotik_profile.router.is_active
                and mikrotik_profile.router.tenant_id == subscription.tenant_id
                else None
            )

            def _actually_online():
                # BYPASS_MAC is what actually grants internet now  not
                # CREATE_USER, which only creates a record/fallback
                # account.
                #
                # Scoped to THIS payment's own InternetSession.login_time
                # not just "does a DONE bypass job for this MAC exist,
                # ever". Without that scoping, any phone that had EVER
                # been bypassed before (a past purchase, days ago, long
                # since expired) made this return True instantly for a
                # brand-new payment, before its own bypass job had even
                # been created  reporting "Connected" while the customer
                # genuinely had no internet.
                if not router or not mac_address:
                    return False
                if isinstance(get_mikrotik_service(router), RadiusBackend):
                    from apps.mikrotik.radius import has_recent_radius_session
                    return has_recent_radius_session(subscription, router, mac_address)
                session = InternetSession.objects.filter(
                    payment=payment, mac_address=mac_address,
                ).order_by('-login_time').first()
                if not session or not session.login_time:
                    return False
                session_router = session.router or router
                if not session_router:
                    return False
                bypass_job = latest_bypass_job(session_router, mac_address, session.login_time)
                if bypass_job and bypass_job.status == MikroTikJob.Status.DONE:
                    return True
                if bypass_job and bypass_job.status == MikroTikJob.Status.FAILED:
                    response['warning'] = (
                        'The router could not apply the device bypass. '
                        'Tap reconnect to try again.'
                    )
                elif bypass_job and bypass_job.status == MikroTikJob.Status.PENDING:
                    if not get_mikrotik_service(session_router).test_connection().connected:
                        response['warning'] = (
                            'Payment confirmed, but the router agent is offline. '
                            'Keep your device connected and retry when it is back online.'
                        )
                return False

            connected = _actually_online()
            response['connected'] = connected
        elif is_pppoe:
            response['warning'] = 'The payment is confirmed, but its PPPoE subscription is not available yet.'
    return JsonResponse(response)

def _parse_transaction_date(value):
    """Daraja sends TransactionDate as an int like 20240521123456."""
    try:
        return timezone.make_aware(datetime.datetime.strptime(str(value), '%Y%m%d%H%M%S'))
    except (ValueError, TypeError):
        return timezone.now()


def _audit_payment_callback(request, checkout_request_id, result_code, outcome, payment=None):
    checkout_hash = hashlib.sha256(
        str(checkout_request_id).encode('utf-8'),
    ).hexdigest()
    payload_hash = hashlib.sha256(request.body).hexdigest()
    PaymentCallbackAudit.objects.get_or_create(
        checkout_request_hash=checkout_hash,
        payload_sha256=payload_hash,
        outcome=outcome,
        defaults={
            'payment': payment,
            'result_code': str(result_code)[:32],
        },
    )


def reconnect_by_code(request):
    """
    Self-service recovery: a customer whose payment succeeded but whose
    device never got connected (or who wants to switch devices) pastest
    
    their M-Pesa code here instead of paying again.

    Lives as a section at the bottom of the landing page (see
    customers/landing.html#reconnect), alongside the voucher option  
    both funnel into apps.mikrotik.services.connect_customer_device so
    the one-payment-one-device rule is enforced identically either way.

    Never re-verifies the payment with Safaricom  it trusts our own
    Payment record, which was itself only ever marked SUCCESS by a real
    Daraja callback (see mpesa_callback below).
    """
    back = reverse('customers:landing') + '#reconnect'
    ajax = _is_ajax(request)

    def fail(msg):
        if ajax:
            return JsonResponse({'success': False, 'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(back)

    if request.method != 'POST':
        return redirect(back)
    if is_rate_limited(request, 'payment-reconnect-ip', 120, 600):
        return rate_limited_json('Too many reconnect attempts. Try again later.', 600)

    code = extract_mpesa_code(request.POST.get('code', ''))
    if not code:
        return fail("That doesn't look like an M-Pesa code  paste the code "
                    "(e.g. SFH3JT6LKQ) or the whole confirmation message.")
    if is_rate_limited(request, 'payment-reconnect-code', 5, 600, subject=code):
        return rate_limited_json('Too many attempts for this payment code. Try again later.', 600)

    payment = (
        Payment.objects
        .filter(
            mpesa_receipt_number__iexact=code,
            status__in=(Payment.Status.SUCCESS, Payment.Status.VERIFYING),
        )
        .select_related('customer', 'package', 'subscription')
        .first()
    )
    if not payment:
        return fail("We couldn't find a completed payment with that code. Double-check it and try again.")
    if payment.status == Payment.Status.VERIFYING:
        from .payment_services import process_customer_payment

        process_customer_payment(payment.pk)
        payment.refresh_from_db()
    if payment.status == Payment.Status.VERIFYING:
        return fail(
            'We found this M-Pesa code, but payment confirmation is still in progress. '
            'Wait a few seconds and try again; do not pay again.'
        )
    if payment.status != Payment.Status.SUCCESS:
        return fail(
            'We could not confirm this payment yet. Please contact support and do not pay again.'
        )

    subscription = getattr(payment, 'subscription', None) or Subscription.objects.filter(
        customer=payment.customer,
        package=payment.package,
        status=Subscription.Status.ACTIVE,
        expiry_time__gt=timezone.now(),
    ).order_by('-expiry_time').first()
    if not subscription:
        return fail("We couldn't find an active package for that code. Double-check it and try again.")
    if not subscription.is_currently_entitled():
        return fail("This code's session has expired  that package's time has run out.")

    warning = connect_payment_device(request, payment)
    profile = getattr(payment.package, 'mikrotik_profile', None)
    access_token = None
    if profile and profile.service_type == profile.ServiceType.PPPOE:
        access_token = payment.issue_access_token()
        payment.save(update_fields=['access_token_hash', 'updated_at'])
        request.session[f'payment_status_token_{payment.pk}'] = access_token

    if ajax:
        data = {'success': True, 'payment_id': payment.id, 'warning': warning}
        if access_token:
            data.update({'access_type': 'PPPOE', 'access_token': access_token})
        return JsonResponse(data)

    if warning:
        messages.warning(request, warning)
    if access_token:
        return redirect('billing:payment_waiting', payment_id=payment.id)
    messages.success(request, f"Reconnected  your {payment.package.name} package is active "
                               f"until {subscription.expiry_time:%d %b, %H:%M}.")
    return redirect(back)



@csrf_exempt
@require_POST
def mpesa_callback(request):
    """
    Safaricom posts here once the customer has responded to the STK
    prompt. The callback is recorded for asynchronous STK Query verification;
    it never marks a payment successful or provisions router access itself.
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)

    if not isinstance(body, dict) or not isinstance(body.get('Body'), dict):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)
    stk_callback = body['Body'].get('stkCallback', {})
    if not isinstance(stk_callback, dict):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid callback'}, status=400)
    checkout_request_id = stk_callback.get('CheckoutRequestID')
    result_code = stk_callback.get('ResultCode')

    if not checkout_request_id or result_code is None:
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Missing callback identifiers'}, status=400)

    callback_items = {}
    metadata = stk_callback.get('CallbackMetadata', {})
    if str(result_code) == '0':
        items = metadata.get('Item', []) if isinstance(metadata, dict) else []
        if not isinstance(items, list):
            _audit_payment_callback(
                request,
                checkout_request_id,
                result_code,
                PaymentCallbackAudit.Outcome.INVALID_METADATA,
            )
            return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid callback metadata'}, status=400)
        callback_items = {
            item.get('Name'): item.get('Value')
            for item in items
            if isinstance(item, dict) and item.get('Name')
        }

    with transaction.atomic():
        try:
            payment = Payment._base_manager.select_for_update().get(
                checkout_request_id=checkout_request_id,
            )
        except Payment.DoesNotExist:
            _audit_payment_callback(
                request,
                checkout_request_id,
                result_code,
                PaymentCallbackAudit.Outcome.UNKNOWN_CHECKOUT,
            )
            logger.warning(
                'Callback for unknown checkout hash %s',
                hashlib.sha256(str(checkout_request_id).encode('utf-8')).hexdigest(),
            )
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})

        if payment.status == Payment.Status.SUCCESS:
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Already processed'})

        if payment.status not in (Payment.Status.PENDING, Payment.Status.VERIFYING):
            return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Already processed'})

        receipt = None
        transaction_time = None
        if str(result_code) == '0':
            try:
                callback_amount = Decimal(str(callback_items.get('Amount')))
            except (InvalidOperation, TypeError):
                _audit_payment_callback(
                    request,
                    checkout_request_id,
                    result_code,
                    PaymentCallbackAudit.Outcome.INVALID_METADATA,
                    payment,
                )
                return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Missing or invalid amount'}, status=400)
            receipt = str(callback_items.get('MpesaReceiptNumber') or '').strip()
            if callback_amount != payment.amount or not receipt or len(receipt) > 32:
                _audit_payment_callback(
                    request,
                    checkout_request_id,
                    result_code,
                    PaymentCallbackAudit.Outcome.PAYMENT_MISMATCH,
                    payment,
                )
                logger.warning(
                    'Rejected M-Pesa callback metadata for payment %s: amount or receipt mismatch',
                    payment.pk,
                )
                return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Payment metadata mismatch'}, status=400)
            if Payment._base_manager.filter(
                mpesa_receipt_number=receipt,
            ).exclude(pk=payment.pk).exists():
                _audit_payment_callback(
                    request,
                    checkout_request_id,
                    result_code,
                    PaymentCallbackAudit.Outcome.RECEIPT_REUSED,
                    payment,
                )
                logger.warning('Rejected reused M-Pesa receipt for payment %s', payment.pk)
                return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Receipt already used'}, status=409)
            transaction_time = _parse_transaction_date(callback_items.get('TransactionDate'))

        payment.status = Payment.Status.VERIFYING
        payment.mpesa_receipt_number = receipt
        payment.transaction_timestamp = transaction_time
        payment.raw_callback_payload = None
        try:
            with transaction.atomic():
                payment.save(update_fields=[
                    'status', 'mpesa_receipt_number', 'transaction_timestamp',
                    'raw_callback_payload', 'updated_at',
                ])
        except IntegrityError:
            _audit_payment_callback(
                request,
                checkout_request_id,
                result_code,
                PaymentCallbackAudit.Outcome.RECEIPT_REUSED,
                payment,
            )
            logger.warning('Rejected concurrent reuse of M-Pesa receipt for payment %s', payment.pk)
            return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Receipt already used'}, status=409)

    return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})
