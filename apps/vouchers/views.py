"""
Voucher redemption: another way to get connected besides M-Pesa. Staff
generate codes ahead of time (see admin-portal Vouchers page / Django
admin's VoucherBatch); a customer redeems one here.

AJAX-only, mirroring the M-Pesa reconnect flow's JSON contract exactly  
the landing page shows a loading spinner and polls voucher_status until
the router confirms the bypass, instead of a full-page redirect with no
feedback while the customer waits.
"""
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from apps.billing.models import Subscription
from apps.billing.utils import normalize_phone_number
from apps.customers.models import Customer
from apps.mikrotik.services import RadiusBackend, connect_voucher_device, get_mikrotik_service
from apps.mikrotik.credentials import pppoe_credentials, token_matches
from apps.mikrotik.models import InternetSession, MikroTikJob
from .models import Voucher


def redeem_voucher(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request.'}, status=405)

    raw_code = request.POST.get('voucher_code', '').strip().upper()
    raw_phone = request.POST.get('voucher_phone', '').strip()

    if not raw_code:
        return JsonResponse({'success': False, 'error': 'Enter your voucher code.'})

    phone_number = normalize_phone_number(raw_phone)
    if not phone_number:
        return JsonResponse({'success': False, 'error': 'Enter a valid Safaricom number, e.g. 0712345678.'})

    vouchers = Voucher.objects.filter(code__iexact=raw_code)
    tenant_id = getattr(getattr(request, 'tenant', None), 'pk', None)
    if tenant_id:
        vouchers = vouchers.filter(package__tenant_id=tenant_id)
    voucher = vouchers.select_related('package', 'customer').first()
    if not voucher:
        return JsonResponse({'success': False, 'error': "We couldn't find a voucher with that code."})

    if voucher.expiry_date and voucher.expiry_date < timezone.now():
        if voucher.status == Voucher.Status.UNUSED:
            voucher.status = Voucher.Status.EXPIRED
            voucher.save(update_fields=['status'])
        return JsonResponse({'success': False, 'error': 'This voucher has expired.'})

    customer, _ = Customer.objects.get_or_create(
        phone_number=phone_number, defaults={'full_name': phone_number}
    )

    if voucher.status == Voucher.Status.UNUSED:
        if voucher.customer_id and voucher.customer_id != customer.id:
            return JsonResponse({'success': False, 'error': 'This voucher was issued to a different phone number.'})
        subscription = Subscription.activate_from_voucher(customer, voucher.package, voucher)
        voucher.status = Voucher.Status.USED
        voucher.customer = customer
        voucher.activation_date = timezone.now()
        voucher.save(update_fields=['status', 'customer', 'activation_date'])
    elif voucher.status == Voucher.Status.USED:
        if voucher.customer_id != customer.id:
            return JsonResponse({'success': False, 'error': 'This voucher has already been used by someone else.'})
        subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
        if not subscription or not subscription.is_currently_entitled():
            return JsonResponse({'success': False, 'error': "This voucher's time has already run out."})
    else:
        return JsonResponse({'success': False, 'error': "This voucher isn't usable anymore."})

    warning = connect_voucher_device(request, voucher)
    response = {'success': True, 'voucher_id': voucher.id, 'warning': warning}
    profile = getattr(voucher.package, 'mikrotik_profile', None)
    if profile and profile.service_type == profile.ServiceType.PPPOE:
        access_token = voucher.issue_access_token()
        voucher.save(update_fields=['access_token_hash'])
        response.update({'access_type': 'PPPOE', 'access_token': access_token})
    return JsonResponse(response)


def voucher_status(request, voucher_id):
    """Polled by the landing page after redeem   only trusts a DONE
    BYPASS_MAC job for THIS exact mac, created after this session's
    login_time, same discipline as billing.views.payment_status."""
    vouchers = Voucher.objects.filter(pk=voucher_id)
    tenant_id = getattr(getattr(request, 'tenant', None), 'pk', None)
    if tenant_id:
        vouchers = vouchers.filter(package__tenant_id=tenant_id)
    voucher = get_object_or_404(vouchers.select_related('package'), pk=voucher_id)
    profile = getattr(voucher.package, 'mikrotik_profile', None)
    if profile and profile.service_type == profile.ServiceType.PPPOE:
        supplied_token = request.headers.get('Authorization', '')
        if supplied_token.startswith('Bearer '):
            supplied_token = supplied_token[7:].strip()
        if not token_matches(supplied_token, voucher.access_token_hash):
            return JsonResponse({'detail': 'A valid voucher access token is required.'}, status=403)

        subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
        if not subscription or not subscription.is_currently_entitled():
            return JsonResponse({
                'access_type': 'PPPOE', 'credentials_ready': False,
                'connected': False, 'warning': "This voucher's time has already run out.",
            })
        warning = connect_voucher_device(request, voucher)
        if warning:
            return JsonResponse({
                'access_type': 'PPPOE', 'credentials_ready': False,
                'connected': False, 'warning': warning,
            })

        username, password = pppoe_credentials(subscription)
        router = profile.router
        if isinstance(get_mikrotik_service(router), RadiusBackend):
            from apps.mikrotik.radius import (
                has_recent_radius_session, pppoe_radius_account_ready,
            )
            credentials_ready = pppoe_radius_account_ready(subscription, router, username)
            connected = has_recent_radius_session(subscription, router, username)
            response = {
                'access_type': 'PPPOE',
                'credentials_ready': credentials_ready,
                'connected': connected,
            }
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
            session.get('username') == username and session.get('service_type') == 'PPPOE'
            for session in (router.cached_active_sessions or [])
        )
        response = {
            'access_type': 'PPPOE',
            'credentials_ready': credentials_ready,
            'connected': connected,
        }
        if credentials_ready:
            response.update({'pppoe_username': username, 'pppoe_password': password})
        if latest_job and latest_job.status == MikroTikJob.Status.FAILED:
            response['warning'] = latest_job.result_detail or 'The router could not create the PPPoE account.'
        return JsonResponse(response)

    mac_address = (request.GET.get('mac') or voucher.mac_address).upper().replace('-', ':')
    profile = getattr(voucher.package, 'mikrotik_profile', None)
    router = (
        profile.router
        if profile and profile.router.is_active and profile.router.tenant_id == voucher.tenant_id
        else None
    )
    if router and isinstance(get_mikrotik_service(router), RadiusBackend):
        from apps.mikrotik.radius import has_recent_radius_session
        subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
        connected = bool(
            subscription
            and has_recent_radius_session(subscription, router, mac_address)
        )
        warning = None
        if not connected and voucher.status == Voucher.Status.USED and subscription and subscription.is_currently_entitled():
            warning = connect_voucher_device(request, voucher)
        response = {'connected': connected}
        if warning:
            response['warning'] = warning
        return JsonResponse(response)

    session = InternetSession.objects.filter(
        voucher=voucher, mac_address=mac_address,
    ).order_by('-login_time').first()
    router = session.router if session else None

    connected = False
    if router and mac_address:
        if session and session.login_time:
            connected = MikroTikJob.objects.filter(
                router=router, job_type=MikroTikJob.JobType.BYPASS_MAC,
                payload__mac_address=mac_address,
                status=MikroTikJob.Status.DONE,
                created_at__gte=session.login_time,
            ).exists()

    response = {'connected': connected}

    # Self-heal, same idea as billing.views.payment_status: if nothing is
    # in flight for this device (the first bypass job FAILED, or was never
    # queued because the router was briefly unreachable), re-assert it
    # instead of leaving the customer on "Connecting" until the page
    # times out. A PENDING job means the agent just hasn't reached it yet,
    # so we leave that alone rather than piling on duplicates every poll.
    if not connected and router and mac_address and voucher.status == Voucher.Status.USED:
        session = InternetSession.objects.filter(
            voucher=voucher, mac_address=mac_address,
        ).order_by('-login_time').first()
        in_flight = bool(session and session.login_time) and MikroTikJob.objects.filter(
            router=router, job_type=MikroTikJob.JobType.BYPASS_MAC,
            payload__mac_address=mac_address,
            status=MikroTikJob.Status.PENDING,
            created_at__gte=session.login_time,
        ).exists()
        subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
        still_entitled = bool(subscription and subscription.is_currently_entitled())
        if not in_flight and still_entitled:
            warning = connect_voucher_device(request, voucher)
            if warning:
                response['warning'] = warning

    return JsonResponse(response)