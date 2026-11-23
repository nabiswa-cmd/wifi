import hashlib
from functools import wraps

from django.contrib.auth import authenticate, login, logout
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.models import User
from apps.core.rate_limits import is_rate_limited
from apps.tenants.models import Tenant

from .forms import TenantAccessStartForm, TenantDeleteForm
from .models import (
    FeatureFlag,
    PlatformAccessGrant,
    PlatformAuditEvent,
    PlatformStaff,
)
from .services import (
    clear_feature_override,
    end_tenant_access,
    get_tenant_support_snapshot,
    log_platform_event,
    permanently_delete_tenant,
    set_feature_override,
    start_tenant_access,
    TenantDeletionError,
)
from .totp import new_totp_secret, provisioning_uri, verify_totp


def _login_key(request, identity):
    ip_address = (
        request.META.get('HTTP_X_REAL_IP', '').strip()
        or request.META.get('REMOTE_ADDR', '')
    )
    value = f'{ip_address}:{identity.casefold()}'
    return 'platform-login:' + hashlib.sha256(value.encode('utf-8')).hexdigest()


def _limited(key):
    return cache.get(key, 0) >= 5


def _record_failure(key):
    if not cache.add(key, 1, timeout=900):
        try:
            cache.incr(key)
        except ValueError:
            cache.add(key, 1, timeout=900)


def _pending_staff(request):
    user_id = request.session.get('platform_pending_user_id')
    if user_id is None and getattr(request.user, 'is_authenticated', False):
        user_id = request.user.pk
        request.session['platform_pending_user_id'] = user_id
    return PlatformStaff.objects.select_related('user').filter(
        user_id=user_id,
        is_active=True,
        user__is_active=True,
    ).first()


def _complete_login(request, staff, step):
    updated = PlatformStaff.objects.filter(
        pk=staff.pk,
        is_active=True,
        totp_last_step__lt=step,
    ).update(totp_enabled=True, totp_last_step=step, updated_at=timezone.now())
    if not updated:
        return False
    staff.user.backend = 'django.contrib.auth.backends.ModelBackend'
    login(request, staff.user, backend=staff.user.backend)
    request.session.pop('platform_pending_user_id', None)
    request.session['platform_mfa_user_id'] = staff.user_id
    log_platform_event(request, 'platform.authenticated', metadata={'mfa': 'totp'})
    return True


@require_http_methods(['GET', 'POST'])
def platform_login(request):
    if (
        getattr(request.user, 'is_authenticated', False)
        and request.session.get('platform_mfa_user_id') == request.user.pk
    ):
        return redirect('platform:dashboard')

    error = ''
    if request.method == 'POST':
        identity = (request.POST.get('username') or '').strip()
        if is_rate_limited(request, 'platform-login-ip', 60, 900):
            return render(request, 'platform/login.html', {
                'error': 'Too many sign-in attempts. Try again in 15 minutes.',
            }, status=429)
        key = _login_key(request, identity)
        if _limited(key):
            return render(request, 'platform/login.html', {
                'error': 'Too many sign-in attempts. Try again in 15 minutes.',
            }, status=429)

        user = authenticate(
            request,
            username=identity,
            password=request.POST.get('password'),
        )
        if user is None and '@' in identity:
            matches = list(User._base_manager.filter(email__iexact=identity)[:2])
            if len(matches) == 1:
                user = authenticate(
                    request,
                    username=matches[0].get_username(),
                    password=request.POST.get('password'),
                )
        staff = PlatformStaff.objects.filter(
            user=user,
            is_active=True,
            user__is_active=True,
        ).select_related('user').first() if user else None
        if staff:
            cache.delete(key)
            request.session.cycle_key()
            request.session['platform_pending_user_id'] = staff.user_id
            if staff.totp_enabled:
                return redirect('platform:mfa_verify')
            return redirect('platform:mfa_setup')
        _record_failure(key)
        error = 'Sign-in failed. Check your credentials or platform access.'

    return render(request, 'platform/login.html', {'error': error})


@require_GET
def mfa_setup(request):
    staff = _pending_staff(request)
    if staff is None:
        return redirect('platform:login')
    if staff.totp_enabled:
        return redirect('platform:mfa_verify')
    if not staff.totp_secret:
        staff.totp_secret = new_totp_secret()
        staff.save(update_fields=['totp_secret', 'updated_at'])
    return render(request, 'platform/mfa_setup.html', {
        'secret': staff.totp_secret,
        'provisioning_uri': provisioning_uri(staff.totp_secret, staff.user.username),
    })


@require_POST
def mfa_setup_verify(request):
    staff = _pending_staff(request)
    if staff is None:
        return redirect('platform:login')
    if not staff.totp_secret:
        return redirect('platform:mfa_setup')
    key = _login_key(request, staff.user.username)
    if _limited(key):
        return render(request, 'platform/mfa_setup.html', {
            'secret': staff.totp_secret,
            'provisioning_uri': provisioning_uri(staff.totp_secret, staff.user.username),
            'error': 'Too many verification attempts. Try again in 15 minutes.',
        }, status=429)
    token = (request.POST.get('code') or '').strip()
    step = verify_totp(staff.totp_secret, token, staff.totp_last_step)
    if step is None or not _complete_login(request, staff, step):
        _record_failure(key)
        return render(request, 'platform/mfa_setup.html', {
            'secret': staff.totp_secret,
            'provisioning_uri': provisioning_uri(staff.totp_secret, staff.user.username),
            'error': 'The code is invalid or has already been used.',
        }, status=400)
    cache.delete(key)
    return redirect('platform:dashboard')


@require_GET
def mfa_verify(request):
    staff = _pending_staff(request)
    if staff is None:
        return redirect('platform:login')
    if not staff.totp_enabled:
        return redirect('platform:mfa_setup')
    if not staff.totp_secret:
        return render(request, 'platform/mfa_verify.html', {
            'error': 'Authenticator setup is incomplete. Contact a platform owner.',
        }, status=503)
    return render(request, 'platform/mfa_verify.html')


@require_POST
def mfa_verify_code(request):
    staff = _pending_staff(request)
    if staff is None:
        return redirect('platform:login')
    if not staff.totp_enabled:
        return redirect('platform:mfa_setup')
    if not staff.totp_secret:
        return render(request, 'platform/mfa_verify.html', {
            'error': 'Authenticator setup is incomplete. Contact a platform owner.',
        }, status=503)
    key = _login_key(request, staff.user.username)
    if _limited(key):
        return render(request, 'platform/mfa_verify.html', {
            'error': 'Too many verification attempts. Try again in 15 minutes.',
        }, status=429)
    step = verify_totp(
        staff.totp_secret,
        (request.POST.get('code') or '').strip(),
        staff.totp_last_step,
    )
    if step is None or not _complete_login(request, staff, step):
        _record_failure(key)
        return render(request, 'platform/mfa_verify.html', {
            'error': 'The verification code is invalid or has already been used.',
        }, status=400)
    cache.delete(key)
    return redirect('platform:dashboard')


@require_POST
@require_POST
def platform_logout(request):
    if getattr(request.user, 'is_authenticated', False):
        staff = PlatformStaff.objects.filter(
            user=request.user,
            is_active=True,
        ).first()
        grant_id = request.session.get('platform_access_grant_id')
        if staff and grant_id:
            grant = PlatformAccessGrant.objects.filter(
                pk=grant_id,
                actor_id=request.user.pk,
                ended_at__isnull=True,
            ).first()
            if grant:
                end_tenant_access(request, grant)
        if staff:
            log_platform_event(request, 'platform.logout')
    logout(request)
    return redirect('platform:login')


def platform_required(permission):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not getattr(request, 'is_platform_host', False):
                return HttpResponseForbidden('This page is available on the platform admin host.')
            staff = getattr(request, 'platform_staff', None)
            if staff is None or not staff.has_permission(permission):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped
    return decorator


@require_GET
@platform_required('tenants.view')
def dashboard(request):
    query = (request.GET.get('q') or '').strip()
    tenants = Tenant.objects.all()
    if query:
        tenants = tenants.filter(
            Q(name__icontains=query)
            | Q(slug__icontains=query)
            | Q(primary_domain__icontains=query)
        )
    return render(request, 'platform/dashboard.html', {
        'tenants': tenants[:100],
        'query': query,
        'staff': request.platform_staff,
        'active_grant': getattr(request, 'platform_access_grant', None),
    })


@require_GET
@platform_required('tenants.view')
def tenant_detail(request, tenant_id):
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    grant = getattr(request, 'platform_access_grant', None)
    if grant and grant.tenant_id != tenant.pk:
        raise PermissionDenied
    if grant:
        snapshot = get_tenant_support_snapshot(request, grant)
        form = None
    else:
        snapshot = None
        form = TenantAccessStartForm()
    can_delete = (
        request.platform_staff.role == PlatformStaff.Role.OWNER
        and grant is None
    )
    return render(request, 'platform/tenant_detail.html', {
        'tenant': tenant,
        'grant': grant,
        'snapshot': snapshot,
        'form': form,
        'can_delete': can_delete,
        'delete_form': TenantDeleteForm(tenant=tenant) if can_delete else None,
    })


@require_POST
@platform_required('tenants.support_access')
def start_access(request, tenant_id):
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    form = TenantAccessStartForm(request.POST)
    if not form.is_valid():
        return render(request, 'platform/tenant_detail.html', {
            'tenant': tenant,
            'form': form,
            'grant': None,
            'snapshot': None,
            'can_delete': request.platform_staff.role == PlatformStaff.Role.OWNER,
            'delete_form': (
                TenantDeleteForm(tenant=tenant)
                if request.platform_staff.role == PlatformStaff.Role.OWNER else None
            ),
        }, status=400)
    grant = start_tenant_access(request, tenant, form.cleaned_data['reason'])
    request.session['platform_access_grant_id'] = grant.pk
    return redirect('platform:tenant_detail', tenant_id=tenant.pk)


@require_POST
@platform_required('tenants.manage')
def delete_tenant(request, tenant_id):
    if request.platform_staff.role != PlatformStaff.Role.OWNER:
        raise PermissionDenied
    if getattr(request, 'platform_access_grant', None) is not None:
        raise PermissionDenied

    tenant = get_object_or_404(Tenant, pk=tenant_id)
    delete_form = TenantDeleteForm(request.POST, tenant=tenant)
    if not delete_form.is_valid():
        return render(request, 'platform/tenant_detail.html', {
            'tenant': tenant,
            'grant': None,
            'snapshot': None,
            'form': TenantAccessStartForm(),
            'can_delete': True,
            'delete_form': delete_form,
        }, status=400)
    try:
        permanently_delete_tenant(
            request,
            tenant,
            delete_form.cleaned_data['confirmation'],
        )
    except TenantDeletionError as exc:
        delete_form.add_error(None, str(exc))
        return render(request, 'platform/tenant_detail.html', {
            'tenant': tenant,
            'grant': None,
            'snapshot': None,
            'form': TenantAccessStartForm(),
            'can_delete': True,
            'delete_form': delete_form,
        }, status=409)

    messages.success(request, f'Tenant "{tenant.name}" and its tenant data were permanently deleted.')
    return redirect('platform:dashboard')


@require_POST
@platform_required('tenants.view')
def stop_access(request):
    grant = getattr(request, 'platform_access_grant', None)
    if grant is not None:
        end_tenant_access(request, grant)
    request.session.pop('platform_access_grant_id', None)
    return redirect('platform:dashboard')


@require_GET
@platform_required('staff.view')
def audit_events(request):
    events = PlatformAuditEvent.objects.select_related(
        'actor', 'target_tenant',
    ).order_by('-created_at')[:200]
    return render(request, 'platform/audit_events.html', {'events': events})


@require_GET
@platform_required('features.manage')
def feature_flags(request):
    flags = FeatureFlag.objects.prefetch_related(
        'tenant_overrides__tenant',
    )
    tenants = Tenant.objects.order_by('name')
    return render(request, 'platform/feature_flags.html', {
        'flags': flags,
        'tenants': tenants,
    })


@require_POST
@platform_required('features.manage')
def update_feature_flag(request, flag_id):
    flag = get_object_or_404(FeatureFlag, pk=flag_id)
    value = request.POST.get('default_enabled')
    if value not in ('true', 'false'):
        return HttpResponseBadRequest('Choose an explicit default state.')
    enabled = value == 'true'
    flag.default_enabled = enabled
    flag.save(update_fields=['default_enabled', 'updated_at'])
    log_platform_event(
        request,
        'feature.default.updated',
        target_model='FeatureFlag',
        target_id=flag.pk,
        metadata={'key': flag.key, 'enabled': enabled},
    )
    return redirect('platform:feature_flags')


@require_POST
@platform_required('features.manage')
def update_tenant_feature(request, flag_id):
    flag = get_object_or_404(FeatureFlag, pk=flag_id)
    try:
        tenant_id = int(request.POST.get('tenant_id', ''))
    except (TypeError, ValueError):
        raise Http404('Tenant not found.')
    value = request.POST.get('enabled')
    if value not in ('true', 'false'):
        return HttpResponseBadRequest('Choose an explicit tenant feature state.')
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    enabled = value == 'true'
    set_feature_override(request, tenant, flag, enabled)
    return redirect('platform:feature_flags')


@require_POST
@platform_required('features.manage')
def reset_tenant_feature(request, flag_id, tenant_id):
    flag = get_object_or_404(FeatureFlag, pk=flag_id)
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    clear_feature_override(request, tenant, flag)
    return redirect('platform:feature_flags')
