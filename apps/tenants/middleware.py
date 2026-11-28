from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponseForbidden, HttpResponseNotFound
from django.utils.deprecation import MiddlewareMixin

from .context import reset_current_tenant, set_current_tenant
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


class TenantResolutionMiddleware(MiddlewareMixin):
    def process_request(self, request):
        hostname = urlsplit(f'//{request.get_host()}').hostname
        if not hostname:
            return HttpResponseNotFound('Business not found.')
        hostname = hostname.rstrip('.').lower()

        tenant = Tenant.objects.filter(primary_domain__iexact=hostname).first()
        base_domain = settings.PLATFORM_BASE_DOMAIN
        if tenant is None and base_domain:
            if hostname in (base_domain, f'www.{base_domain}'):
                tenant = Tenant.objects.filter(
                    slug=settings.PLATFORM_DEFAULT_TENANT_SLUG,
                ).first()
            else:
                suffix = f'.{base_domain}'
                if hostname.endswith(suffix):
                    subdomain = hostname[:-len(suffix)]
                    if subdomain and '.' not in subdomain:
                        tenant = Tenant.objects.filter(slug=subdomain).first()

        if tenant is None and not base_domain:
            candidates = Tenant.objects.exclude(status=Tenant.Status.CLOSED)
            if candidates.count() == 1:
                candidate = candidates.first()
                if candidate.primary_domain is None:
                    tenant = candidate
        if tenant is None or tenant.status not in (Tenant.Status.TRIAL, Tenant.Status.ACTIVE):
            return HttpResponseNotFound('Business not found.')

        user = getattr(request, 'user', None)
        membership = None
        if user and user.is_authenticated and getattr(user, 'is_staff_account', False):
            membership = TenantMembership.objects.filter(
                user=user, tenant=tenant, is_active=True,
            ).select_related('role').first()
            if (
                not membership
                and request.path not in PUBLIC_AUTH_PATHS
                and Tenant.objects.exclude(status=Tenant.Status.CLOSED).count() > 1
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
        return None

    def process_response(self, request, response):
        token = getattr(request, '_tenant_context_token', None)
        if token is not None:
            reset_current_tenant(token)
        return response
