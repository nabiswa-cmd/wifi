from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin

from .models import PlatformAccessGrant, PlatformStaff
from .services import end_tenant_access


PUBLIC_PATHS = {
    '/login/',
    '/logout/',
    '/mfa/setup/',
    '/mfa/setup/verify/',
    '/mfa/verify/',
    '/mfa/verify/submit/',
}


class PlatformHostMiddleware(MiddlewareMixin):
    def process_request(self, request):
        configured_host = request.get_host()
        hostname = urlsplit(f'//{configured_host}').hostname
        base_domain = getattr(settings, 'PLATFORM_BASE_DOMAIN', '').strip('.').lower()
        if hostname and base_domain and hostname.lower().rstrip('.') in (
            base_domain,
            f'www.{base_domain}',
        ):
            if not request.path.startswith('/admin-portal/'):
                request.is_platform_host = True
            return None

        expected_host = getattr(settings, 'PLATFORM_ADMIN_HOST', '')
        if not hostname or not expected_host or hostname.lower().rstrip('.') != expected_host:
            return None

        request.is_platform_host = True
        request.urlconf = 'config.platform_urls'
        if request.path in PUBLIC_PATHS:
            return None

        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            return redirect('/login/')

        staff = PlatformStaff.objects.filter(
            user_id=user.pk,
            is_active=True,
        ).select_related('user').first()
        if staff is None:
            return redirect('/login/')

        request.platform_staff = staff
        mfa_user_id = request.session.get('platform_mfa_user_id')
        if not staff.totp_enabled:
            return redirect('/mfa/setup/')
        if mfa_user_id != user.pk:
            request.session['platform_pending_user_id'] = user.pk
            return redirect('/mfa/verify/')

        if request.path.startswith('/django-admin/') and not user.is_superuser:
            return HttpResponseForbidden('Django admin access requires a platform owner.')

        grant_id = request.session.get('platform_access_grant_id')
        if grant_id:
            grant = PlatformAccessGrant.objects.filter(
                pk=grant_id,
                actor_id=user.pk,
                ended_at__isnull=True,
            ).select_related('tenant').first()
            if grant is None:
                request.session.pop('platform_access_grant_id', None)
            elif grant.expires_at <= timezone.now():
                end_tenant_access(request, grant, reason='Support access expired.')
                request.session.pop('platform_access_grant_id', None)
            else:
                request.platform_access_grant = grant
                if (
                    not request.path.startswith('/tenants/')
                    and request.path != '/access/stop/'
                ):
                    return HttpResponseForbidden(
                        'End read-only tenant support access before using other platform pages.'
                    )
                if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.path != '/access/stop/':
                    return HttpResponseForbidden('Tenant support access is read-only.')
        return None
