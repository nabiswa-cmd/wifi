import logging
import json
import uuid

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.billing import mpesa
from apps.core.audit import log_action
from apps.core.rate_limits import is_rate_limited
from apps.tenants.roles import staff_role_name

from . import providers, services
from .forms import SmsActivationForm, SmsComposeForm
from .models import SmsFeaturePayment, SmsFeaturePricing, SmsMessage
from .payments import create_activation_payment, record_activation_callback

logger = logging.getLogger(__name__)


def _allowed(request):
    return staff_role_name(request.user, request.tenant) in ('ADMIN', 'SUPER_ADMIN')


@login_required(login_url='core:admin_login')
def sms_home(request):
    if not _allowed(request):
        return HttpResponseForbidden('Only tenant administrators can send SMS.')
    tenant = request.tenant
    if request.method == 'POST':
        form = SmsComposeForm(request.POST)
        if is_rate_limited(request, 'sms-send', 10, 3600, subject=str(request.user.pk)):
            messages.error(request, 'You are sending too many messages. Please wait and try again.')
        elif form.is_valid():
            try:
                message, created = services.queue_message(
                    tenant, request.user,
                    form.cleaned_data['audience'], form.cleaned_data['body'],
                    custom_numbers=form.cleaned_data['custom_numbers'],
                    idempotency_key=form.cleaned_data['idempotency_key'],
                )
            except services.SmsError as exc:
                messages.error(request, str(exc))
            else:
                if created:
                    log_action(
                        request.user, 'sms.queued', message,
                        new_value={'audience': message.audience, 'recipients': message.recipient_count},
                    )
                    messages.success(
                        request,
                        f'Queued for {message.recipient_count} recipient(s). Delivery starts within a minute.',
                    )
                return redirect('sms:detail', message_id=message.pk)
    else:
        form = SmsComposeForm()
    now = timezone.now()
    activation = services.tenant_sms_activation(tenant, now)
    pricing = SmsFeaturePricing.get_solo()
    pending_activation = SmsFeaturePayment._base_manager.filter(
        tenant=tenant,
        status__in=[SmsFeaturePayment.Status.PENDING, SmsFeaturePayment.Status.VERIFYING],
    ).first()
    return render(request, 'sms/home.html', {
        'form': form,
        # A fresh key per page render: a resubmitted or double-clicked form reuses its key
        # and is recognised as the same message; a corrected form gets a new one.
        'key': uuid.uuid4(),
        'recent': SmsMessage.objects.filter(tenant=tenant).order_by('-created_at')[:25],
        'configured': providers.is_configured(),
        'prefix': services.message_prefix(tenant),
        'used_today': services.sent_in_last_day(tenant),
        'activation': activation,
        'pending_activation': pending_activation,
        'activation_price': pricing.daily_price,
        'activation_form': SmsActivationForm(),
        'can_activate': (
            pricing.daily_price > 0
            and providers.is_configured()
            and services.tenant_may_send(tenant, now)
            and activation is None
            and pending_activation is None
        ),
        'can_send': bool(
            activation
            and providers.is_configured()
            and services.tenant_may_send(tenant, now)
        ),
    })


@login_required(login_url='core:admin_login')
@require_POST
def activate_sms(request):
    if not _allowed(request):
        return HttpResponseForbidden('Only tenant administrators can activate SMS.')
    tenant = request.tenant
    pricing = SmsFeaturePricing.get_solo()
    form = SmsActivationForm(request.POST)
    if not form.is_valid():
        messages.error(request, 'Enter a valid M-Pesa phone number.')
        return redirect('sms:home')
    if pricing.daily_price <= 0:
        messages.error(request, 'The platform operator has not set the SMS activation price yet.')
        return redirect('sms:home')
    if not providers.is_configured():
        messages.error(request, 'SMS delivery is not configured by the platform operator yet.')
        return redirect('sms:home')
    if not services.tenant_may_send(tenant):
        messages.error(request, 'Your platform subscription must be active to activate SMS.')
        return redirect('sms:home')
    if not all((
        settings.MPESA_CONSUMER_KEY,
        settings.MPESA_CONSUMER_SECRET,
        settings.MPESA_SHORTCODE,
        settings.MPESA_PARTY_B,
        settings.MPESA_PASSKEY,
    )):
        messages.error(request, 'The platform M-Pesa account is not configured for payments yet.')
        return redirect('sms:home')
    if is_rate_limited(request, 'sms-activation', 5, 3600, subject=str(request.user.pk)):
        messages.error(request, 'Too many SMS activation attempts. Try again later.')
        return redirect('sms:home')

    try:
        payment = create_activation_payment(
            tenant,
            form.cleaned_data['phone_number'],
            pricing.daily_price,
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('sms:home')

    if settings.PLATFORM_BASE_DOMAIN:
        callback_url = f'https://{settings.PLATFORM_BASE_DOMAIN}{reverse("sms_mpesa_callback")}'
    else:
        callback_url = request.build_absolute_uri(reverse('sms_mpesa_callback'))
    try:
        response = mpesa.stk_push(
            phone_number=payment.phone_number,
            amount=payment.amount,
            account_reference=f'SMS{payment.pk}',
            transaction_desc='SMS 24H ACCESS',
            callback_url=callback_url,
        )
    except (mpesa.MpesaError, requests.RequestException):
        logger.exception('SMS activation STK push failed for tenant %s', tenant.pk)
        payment.status = SmsFeaturePayment.Status.FAILED
        payment.rejection_reason = 'Could not start the M-Pesa prompt.'
        payment.save(update_fields=['status', 'rejection_reason', 'updated_at'])
        messages.error(request, 'M-Pesa could not start the payment prompt. Please try again.')
        return redirect('sms:home')

    checkout_request_id = response.get('CheckoutRequestID')
    if not checkout_request_id:
        payment.status = SmsFeaturePayment.Status.FAILED
        payment.rejection_reason = 'Daraja returned no checkout reference.'
        payment.save(update_fields=['status', 'rejection_reason', 'updated_at'])
        messages.error(request, 'M-Pesa did not return a checkout reference. Please try again.')
        return redirect('sms:home')

    payment.checkout_request_id = checkout_request_id
    payment.merchant_request_id = response.get('MerchantRequestID', '')
    payment.save(update_fields=['checkout_request_id', 'merchant_request_id', 'updated_at'])
    log_action(
        request.user,
        'sms.activation_payment_started',
        payment,
        new_value={'amount': str(payment.amount), 'phone_number': payment.phone_number},
        ip_address=request.META.get('REMOTE_ADDR'),
    )
    messages.success(
        request,
        'M-Pesa prompt sent. SMS activates for 24 hours only after Daraja confirms payment.',
    )
    return redirect('sms:home')


@csrf_exempt
@require_POST
def sms_mpesa_callback(request):
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'ResultCode': 1, 'ResultDesc': 'Invalid payload'}, status=400)
    error = record_activation_callback(body)
    if error:
        return JsonResponse({'ResultCode': 1, 'ResultDesc': error}, status=400)
    return JsonResponse({'ResultCode': 0, 'ResultDesc': 'Accepted'})


@login_required(login_url='core:admin_login')
def sms_detail(request, message_id):
    if not _allowed(request):
        return HttpResponseForbidden('Only tenant administrators can view SMS.')
    message = get_object_or_404(SmsMessage.objects.filter(tenant=request.tenant), pk=message_id)
    return render(request, 'sms/detail.html', {
        'message': message,
        'recipients': message.recipients.order_by('pk')[:500],
    })
