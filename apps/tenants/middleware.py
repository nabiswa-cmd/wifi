from django.http import HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import render
from django.utils.deprecation import MiddlewareMixin
from django.utils import timezone

from apps.billing.models import TenantSubscription
from .context import reset_current_tenant, set_current_tenant
from .hosts import resolve_tenant_host
from .models import Tenant, TenantMembership


PUBLIC_AUTH_PATHS = {
    '/admin-portal/login/',
    '/admin-portal/logout/',
    '/signup/',
    '/signup/verify/',
    '/signup/google/',
    '/signup/google/callback/',
    '/login/google/',
}
PUBLIC_AUTH_PATH_PREFIXES = (
    '/admin-portal/team/set-password/',
)
SUSPENDED_READ_PATHS = {
    '/admin-portal/',
    '/admin-portal/billing/',
    '/admin-portal/connections/',
    '/admin-portal/customers/',
    '/admin-portal/finance/',
    '/admin-portal/payments/',
    '/admin-portal/routers/',
    '/admin-portal/subscriptions/',
    '/admin-portal/usage/',
}
RADIUS_API_PREFIX = '/api/mikrotik/radius/'
PLATFORM_MPESA_CALLBACK_PATH = '/billing/platform/callback/'
SMS_MPESA_CALLBACK_PATH = '/billing/sms/callback/'
# A customer who paid just before the tenant was suspended must still have the
# payment recorded: Safaricom posts here and the callback only records the
# result for later STK Query verification. It never creates a new sale.
CUSTOMER_MPESA_CALLBACK_PATH = '/api/mpesa/callback/'
# The on-site agent must keep receiving expiry/disconnect jobs for customers
# who already paid. New sales cannot happen while suspended (portal is off).
AGENT_PATH_PREFIXES = ('/api/mikrotik/jobs/', '/api/mikrotik/heartbeat/')
INTERNAL_TASK_PATH = '/api/internal/run-scheduled-tasks/'


class TenantResolutionMiddleware(MiddlewareMixin):
    def process_request(self, request):
        if getattr(request, 'is_platform_host', False):
            return None

        if request.path == INTERNAL_TASK_PATH:
            return None

        tenant = resolve_tenant_host(request.get_host())
        if tenant is None:
            return HttpResponseNotFound('Business not found.')

        user = getattr(request, 'user', None)
        membership = None
        if user and user.is_authenticated and getattr(user, 'is_staff_account', False):
            membership_record = TenantMembership.objects.filter(
                user=user, tenant=tenant,
            ).select_related('role').first()
            if membership_record and membership_record.is_active:
                membership = membership_record
            elif membership_record and request.path not in PUBLIC_AUTH_PATHS:
                return HttpResponseForbidden('Your access to this business has been disabled.')
            is_platform_staff = False
            if not membership:
                from apps.platform.models import PlatformStaff

                is_platform_staff = PlatformStaff.objects.filter(
                    user=user,
                ).exists()
            if (
                not membership
                and request.path == '/admin-portal/login/'
                and is_platform_staff
            ):
                return HttpResponseForbidden(
                    'Platform staff must use the separate platform sign-in.'
                )
            if (
                not membership
                and request.path not in PUBLIC_AUTH_PATHS
                and not request.path.startswith(PUBLIC_AUTH_PATH_PREFIXES)
                and (
                    is_platform_staff
                    or Tenant.objects.exclude(status=Tenant.Status.CLOSED).count() > 1
                )
            ):
                return HttpResponseForbidden('You do not have access to this business.')
        elif user and user.is_authenticated:
            customer = getattr(user, 'customer_profile', None)
            if (
                customer is not None
                and customer.tenant_id != tenant.pk
                and request.path not in PUBLIC_AUTH_PATHS
            ):
                return HttpResponseForbidden('You do not have access to this business.')

        request.tenant = tenant
        request.tenant_membership = membership
        request._tenant_context_token = set_current_tenant(tenant)
        subscription_expired = TenantSubscription.objects.filter(
            tenant_id=tenant.pk,
            status__in=[
                TenantSubscription.Status.TRIAL,
                TenantSubscription.Status.ACTIVE,
                TenantSubscription.Status.PAST_DUE,
            ],
            current_period_end__lte=timezone.now(),
        ).exists()
        if tenant.status == Tenant.Status.SUSPENDED or subscription_expired:
            if (
                request.path in PUBLIC_AUTH_PATHS
                or request.path.startswith(PUBLIC_AUTH_PATH_PREFIXES)
                or request.path == PLATFORM_MPESA_CALLBACK_PATH
                or request.path == CUSTOMER_MPESA_CALLBACK_PATH
                or request.path == SMS_MPESA_CALLBACK_PATH
                or request.path.startswith(AGENT_PATH_PREFIXES)
                or request.path.startswith(RADIUS_API_PREFIX)
                or (
                    getattr(user, 'is_superuser', False)
                    and request.path.startswith('/django-admin/')
                )
            ):
                return None

            can_manage_billing = bool(
                membership
                and membership.role.name in ('ADMIN', 'SUPER_ADMIN')
            )
            if can_manage_billing:
                if request.path == '/admin-portal/business-profile/':
                    return None
                if (
                    request.method in ('GET', 'HEAD', 'OPTIONS')
                    and request.path in SUSPENDED_READ_PATHS
                ):
                    return None
                if (
                    request.method == 'POST'
                    and request.path.startswith('/admin-portal/billing/checkout/')
                ):
                    return None
                return render(
                    request,
                    'tenants/suspended.html',
                    status=403,
                )
            return render(request, 'tenants/suspended.html', status=503)
        return None

    def process_response(self, request, response):
        token = getattr(request, '_tenant_context_token', None)
        if token is not None:
            reset_current_tenant(token)
        return response
