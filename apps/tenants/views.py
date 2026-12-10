import base64
import hashlib
import logging
import secrets
import smtplib
import time
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.contrib.auth import login
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.models import Role, StaffProfile, User
from apps.core.rate_limits import is_rate_limited

from .forms import (
    TenantBusinessNameForm,
    TenantBusinessProfileForm,
    RESERVED_TENANT_SLUGS,
    TenantSignupForm,
    TenantSignupVerificationForm,
)
from .hosts import resolve_tenant_host
from .models import Tenant, TenantMembership, TenantSignupVerification

logger = logging.getLogger(__name__)

OTP_LIFETIME = timedelta(minutes=10)
OTP_RESEND_COOLDOWN = timedelta(seconds=60)
OTP_SEND_WINDOW = timedelta(hours=1)
OTP_MAX_SENDS_PER_WINDOW = 5
OTP_MAX_ATTEMPTS = 5
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GOOGLE_USERINFO_URL = 'https://openidconnect.googleapis.com/v1/userinfo'
def _trusted_google_picture_url(value):
    if not isinstance(value, str) or not value:
        return ''
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ''
    hostname = (parsed.hostname or '').lower()
    if (
        parsed.scheme != 'https'
        or parsed.username
        or parsed.password
        or not (hostname == 'googleusercontent.com' or hostname.endswith('.googleusercontent.com'))
    ):
        return ''
    return value[:500]


def _google_oauth_enabled():
    return bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET)


def _google_flow_error(request, flow_state, message, status=400):
    if isinstance(flow_state, dict) and flow_state.get('flow') == 'login':
        return render(request, 'core/login.html', {
            'error': message,
            'google_oauth_enabled': _google_oauth_enabled(),
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=status)
    return _signup_page(request, error=message, status=status)


def _signup_page(request, form=None, business_form=None, error='', status=200):
    return render(request, 'tenants/signup.html', {
        'form': form or TenantSignupForm(),
        'business_form': business_form or TenantBusinessNameForm(),
        'google_oauth_enabled': _google_oauth_enabled(),
        'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        'error': error,
    }, status=status)


def _email_delivery_available():
    return (
        settings.DEBUG
        or settings.EMAIL_BACKEND != 'django.core.mail.backends.console.EmailBackend'
    )


def _tenant_dashboard_url(request, tenant):
    domain = tenant.primary_domain or f'{tenant.slug}.{settings.PLATFORM_BASE_DOMAIN}'
    scheme = 'https' if request.is_secure() else 'http'
    return f'{scheme}://{domain}{reverse("core:dashboard")}'


def _tenant_business_profile_url(request, tenant):
    domain = tenant.primary_domain or f'{tenant.slug}.{settings.PLATFORM_BASE_DOMAIN}'
    scheme = 'https' if request.is_secure() else 'http'
    return f'{scheme}://{domain}{reverse("tenants:business_profile")}'


def _tenant_slug_for_name(name):
    base = slugify(name)[:80].strip('-') or 'isp'
    if base in RESERVED_TENANT_SLUGS:
        base = f'{base}-isp'
    candidate = base
    suffix = 2
    while Tenant.objects.filter(slug=candidate).exists():
        tail = f'-{suffix}'
        candidate = f'{base[:100 - len(tail)].rstrip("-")}{tail}'
        suffix += 1
    return candidate


def _create_tenant_owner(
    email,
    owner_name,
    business_name,
    password_hash=None,
    google_picture_url='',
):
    if not settings.PLATFORM_BASE_DOMAIN:
        raise RuntimeError('PLATFORM_BASE_DOMAIN must be configured before tenant signup is enabled.')

    email = email.strip().lower()
    try:
        with transaction.atomic():
            if User._base_manager.select_for_update().filter(email__iexact=email).exists():
                raise ValueError('An account already uses this email address.')

            display_name = business_name.strip() or 'My ISP'
            slug_name = business_name.strip() or (
                f'isp-{hashlib.sha256(email.encode("utf-8")).hexdigest()[:10]}'
            )
            slug = _tenant_slug_for_name(slug_name)
            tenant = Tenant.objects.create(
                name=display_name,
                slug=slug,
                primary_domain=f'{slug}.{settings.PLATFORM_BASE_DOMAIN}',
                status=Tenant.Status.TRIAL,
            )
            from apps.billing.platform_services import start_trial_subscription
            start_trial_subscription(tenant)

            names = owner_name.strip().split(maxsplit=1)
            owner = User(
                username=f'owner-{hashlib.sha256(email.encode("utf-8")).hexdigest()}',
                email=email,
                first_name=names[0] if names else '',
                last_name=names[1] if len(names) > 1 else '',
                is_staff_account=True,
                google_picture_url=_trusted_google_picture_url(google_picture_url),
            )
            if password_hash:
                owner.password = password_hash
            else:
                owner.set_unusable_password()
            owner.save(force_insert=True)

            admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
            TenantMembership.objects.create(tenant=tenant, user=owner, role=admin_role)
            StaffProfile.objects.create(user=owner, role=admin_role, is_active_staff=True)
    except IntegrityError:
        if User._base_manager.filter(email__iexact=email).exists():
            raise ValueError('An account already uses this email address.') from None
        raise
    return tenant, owner


def _send_signup_otp(pending, code):
    context = {
        'business_name': pending.business_name,
        'code': code,
        'expires_minutes': int(OTP_LIFETIME.total_seconds() // 60),
        'owner_name': pending.owner_name,
    }
    subject = 'Verify your email for LOGIC ISP'
    text_body = render_to_string('emails/tenant_signup_otp.txt', context)
    html_body = render_to_string('emails/tenant_signup_otp.html', context)
    email = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[pending.email],
    )
    email.attach_alternative(html_body, 'text/html')
    if email.send(fail_silently=False) != 1:
        raise OSError('The email backend did not accept the verification email.')


def _send_tenant_welcome(request, tenant, owner):
    if settings.EMAIL_BACKEND == 'django.core.mail.backends.console.EmailBackend':
        return False
    context = {
        'business_name': tenant.name,
        'owner_name': owner.get_full_name() or owner.email,
        'portal_url': _tenant_business_profile_url(request, tenant),
    }
    subject = f'Welcome to LOGIC ISP, {tenant.name}'
    text_body = render_to_string('emails/tenant_welcome.txt', context)
    html_body = render_to_string('emails/tenant_welcome.html', context)
    email = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[owner.email],
    )
    email.attach_alternative(html_body, 'text/html')
    if email.send(fail_silently=False) != 1:
        raise OSError('The email backend did not accept the welcome email.')
    return True


def _notify_tenant_welcome(request, tenant, owner):
    try:
        sent = _send_tenant_welcome(request, tenant, owner)
    except (OSError, smtplib.SMTPException, ValueError):
        logger.exception('Could not send tenant welcome email to %s', owner.email)
        sent = False
    if not sent:
        messages.warning(
            request,
            'Your account is ready, but the welcome email was not delivered. '
            'You can finish setup from Business Profile; check the outgoing email settings to send emails.',
        )


def _send_tenant_profile_notifications(request, tenant):
    from apps.billing.models import Shareholder

    users = [request.user]
    users.extend(
        membership.user
        for membership in TenantMembership.objects.filter(
            tenant=tenant,
            is_active=True,
            role__name__in=(Role.RoleName.ADMIN, Role.RoleName.SUPER_ADMIN),
        ).select_related('user')
    )
    users.extend(
        shareholder.user
        for shareholder in Shareholder._base_manager.filter(
            tenant=tenant,
            is_active=True,
        ).filter(user__isnull=False).select_related('user')
    )
    recipients = {}
    for user in users:
        email_address = (user.email or '').strip()
        if email_address:
            recipients.setdefault(
                email_address.casefold(),
                (email_address, user.get_full_name() or user.username or email_address),
            )

    if settings.EMAIL_BACKEND == 'django.core.mail.backends.console.EmailBackend':
        return 0, len(recipients), False

    portal_url = f"{'https' if request.is_secure() else 'http'}://{tenant.primary_domain}/"
    dashboard_url = _tenant_business_profile_url(request, tenant)
    sent = 0
    failed = 0
    for email_address, recipient_name in recipients.values():
        context = {
            'business_name': tenant.name,
            'dashboard_url': dashboard_url,
            'portal_url': portal_url,
            'recipient_name': recipient_name,
        }
        email = EmailMultiAlternatives(
            subject=f'{tenant.name} portal details have been updated',
            body=render_to_string('emails/tenant_portal_updated.txt', context),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[email_address],
        )
        email.attach_alternative(
            render_to_string('emails/tenant_portal_updated.html', context),
            'text/html',
        )
        try:
            if email.send(fail_silently=False) == 1:
                sent += 1
            else:
                failed += 1
                logger.error('Email backend did not accept a tenant portal update email.')
        except (OSError, smtplib.SMTPException, ValueError):
            failed += 1
            logger.exception('Could not send tenant portal update email to %s', email_address)
    return sent, failed, True


@login_required(login_url='core:admin_login')
@require_http_methods(['GET', 'POST'])
def business_profile(request):
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        return HttpResponseForbidden('A tenant portal is required.')
    staff_profile = getattr(request.user, 'staff_profile', None)
    is_tenant_admin = bool(
        request.user.is_staff_account
        and staff_profile
        and staff_profile.is_active_staff
        and TenantMembership.objects.filter(
        tenant=tenant,
        user=request.user,
        is_active=True,
        role__name__in=(Role.RoleName.ADMIN, Role.RoleName.SUPER_ADMIN),
        ).exists()
    )
    if not is_tenant_admin:
        return HttpResponseForbidden('Only tenant admins can change business profile settings.')

    if request.method == 'POST':
        form = TenantBusinessProfileForm(
            request.POST,
            tenant=tenant,
            platform_base_domain=settings.PLATFORM_BASE_DOMAIN,
        )
        if form.is_valid():
            if not settings.PLATFORM_BASE_DOMAIN:
                form.add_error(None, 'The platform domain is not configured. Contact platform support.')
            else:
                tenant.name = form.cleaned_data['business_name']
                tenant.slug = form.cleaned_data['subdomain']
                tenant.primary_domain = f'{tenant.slug}.{settings.PLATFORM_BASE_DOMAIN}'
                try:
                    with transaction.atomic():
                        tenant.save(update_fields=('name', 'slug', 'primary_domain', 'updated_at'))
                except IntegrityError:
                    tenant.refresh_from_db()
                    form.add_error('subdomain', 'That portal address is already in use. Choose another one.')
                else:
                    sent, failed, email_configured = _send_tenant_profile_notifications(request, tenant)
                    if not email_configured:
                        messages.warning(
                            request,
                            'Your business profile was saved, but emails were not sent because the email backend '
                            'is set to the console. Configure SMTP to send notifications.',
                        )
                    elif failed:
                        messages.warning(
                            request,
                            f'Your business profile was saved. {sent} notification email(s) were accepted, '
                            f'but {failed} could not be delivered. Check email settings and save again to retry.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Your business profile was saved and {sent} notification email(s) were sent.',
                        )
                    return redirect(_tenant_business_profile_url(request, tenant))
    else:
        form = TenantBusinessProfileForm(
            tenant=tenant,
            platform_base_domain=settings.PLATFORM_BASE_DOMAIN,
        )

    portal_domain = tenant.primary_domain or (
        f'{tenant.slug}.{settings.PLATFORM_BASE_DOMAIN}' if settings.PLATFORM_BASE_DOMAIN else ''
    )
    return render(request, 'tenants/business_profile.html', {
        'form': form,
        'portal_domain': portal_domain,
        'platform_base_domain': settings.PLATFORM_BASE_DOMAIN,
    })


def _issue_otp(pending, now):
    if pending.pk and now - pending.last_sent_at < OTP_RESEND_COOLDOWN:
        raise ValueError('Wait one minute before requesting another verification code.')

    if now - pending.send_window_started_at >= OTP_SEND_WINDOW:
        pending.send_window_started_at = now
        pending.sent_in_window = 0
    if pending.sent_in_window >= OTP_MAX_SENDS_PER_WINDOW:
        raise ValueError('Too many verification emails were requested. Try again in an hour.')

    code = f'{secrets.randbelow(1_000_000):06d}'
    pending.otp_hash = make_password(code)
    pending.otp_expires_at = now + OTP_LIFETIME
    pending.last_sent_at = now
    pending.sent_in_window += 1
    pending.attempts = 0
    pending.save()
    return code


@require_http_methods(['GET', 'POST'])
def signup(request):
    if request.method == 'GET':
        return _signup_page(request)
    if is_rate_limited(request, 'tenant-signup-ip', 20, 3600):
        return _signup_page(request, error='Too many signup attempts. Try again later.', status=429)

    if request.POST.get('action') == 'google':
        business_form = TenantBusinessNameForm(request.POST)
        if not business_form.is_valid():
            return _signup_page(
                request,
                form=TenantSignupForm(),
                business_form=business_form,
                status=400,
            )
        return _begin_google_auth(
            request,
            flow='signup',
            business_name=business_form.cleaned_data['business_name'].strip(),
        )

    form = TenantSignupForm(request.POST)
    if not form.is_valid():
        return _signup_page(request, form=form, status=400)
    if not settings.PLATFORM_BASE_DOMAIN:
        form.add_error(None, 'Tenant signup is not available until the platform domain is configured.')
        return _signup_page(request, form=form, status=503)
    if not _email_delivery_available():
        form.add_error(None, 'Email delivery is not configured. Please contact the platform administrator.')
        return _signup_page(request, form=form, status=503)

    email = form.cleaned_data['email']
    if is_rate_limited(request, 'tenant-signup-email', 5, 3600, subject=email.casefold()):
        return _signup_page(request, form=form, error='Too many signup attempts for this email.', status=429)
    if User._base_manager.filter(email__iexact=email).exists():
        form.add_error('email', 'This email cannot be used for a new owner account. Try signing in instead.')
        return _signup_page(request, form=form, status=400)

    now = timezone.now()
    TenantSignupVerification.objects.filter(
        otp_expires_at__lt=now - timedelta(hours=24),
    ).delete()
    code = f'{secrets.randbelow(1_000_000):06d}'
    with transaction.atomic():
        pending, created = TenantSignupVerification.objects.select_for_update().get_or_create(
            email=email,
            defaults={
                'business_name': form.cleaned_data['business_name'].strip(),
                'owner_name': form.cleaned_data['owner_name'].strip(),
                'password_hash': make_password(form.cleaned_data['password']),
                'otp_hash': make_password(code),
                'otp_expires_at': now + OTP_LIFETIME,
                'last_sent_at': now,
                'send_window_started_at': now,
                'sent_in_window': 1,
            },
        )
        if not created:
            try:
                code = _issue_otp(pending, now)
            except ValueError as error:
                form.add_error(None, str(error))
                return _signup_page(request, form=form, status=429)
            pending.business_name = form.cleaned_data['business_name'].strip()
            pending.owner_name = form.cleaned_data['owner_name'].strip()
            pending.password_hash = make_password(form.cleaned_data['password'])
            pending.save(update_fields=['business_name', 'owner_name', 'password_hash'])

    try:
        _send_signup_otp(pending, code)
    except (OSError, smtplib.SMTPException):
        logger.exception('Could not send tenant signup verification email to %s', email)
        form.add_error(None, 'We could not send the verification email. Check the email address or try again later.')
        return _signup_page(request, form=form, status=503)

    request.session['tenant_signup_email'] = email
    request.session.set_expiry(int(OTP_LIFETIME.total_seconds()) + 300)
    return redirect('tenants:signup_verify')


def _verification_page(request, error='', form=None, status=200):
    return render(request, 'tenants/signup_verify.html', {
        'email': request.session.get('tenant_signup_email', ''),
        'error': error,
        'form': form or TenantSignupVerificationForm(),
    }, status=status)


@require_http_methods(['GET', 'POST'])
def verify_signup_email(request):
    email = request.session.get('tenant_signup_email')
    if not email:
        return redirect('tenants:signup')

    if request.method == 'GET':
        if not TenantSignupVerification.objects.filter(email=email).exists():
            request.session.pop('tenant_signup_email', None)
            return redirect('tenants:signup')
        return _verification_page(request)
    if is_rate_limited(request, 'tenant-signup-verify-ip', 40, 3600):
        return _verification_page(
            request,
            error='Too many verification requests. Try again later.',
            status=429,
        )
    if is_rate_limited(request, 'tenant-signup-verify-email', 10, 3600, subject=email.casefold()):
        return _verification_page(
            request,
            error='Too many verification requests. Try again later.',
            status=429,
        )

    if request.POST.get('action') == 'resend':
        now = timezone.now()
        with transaction.atomic():
            pending = TenantSignupVerification.objects.select_for_update().filter(email=email).first()
            if pending is None:
                request.session.pop('tenant_signup_email', None)
                return redirect('tenants:signup')
            try:
                code = _issue_otp(pending, now)
            except ValueError as error:
                return _verification_page(request, error=str(error), form=TenantSignupVerificationForm())
        try:
            _send_signup_otp(pending, code)
        except (OSError, smtplib.SMTPException):
            logger.exception('Could not resend tenant signup verification email to %s', email)
            return _verification_page(
                request,
                error='We could not send another verification email. Try again later.',
                form=TenantSignupVerificationForm(),
            )
        return _verification_page(request, error='A new verification code has been sent.')

    form = TenantSignupVerificationForm(request.POST)
    if not form.is_valid():
        return _verification_page(request, form=form)
    with transaction.atomic():
        pending = TenantSignupVerification.objects.select_for_update().filter(email=email).first()
        if pending is None:
            request.session.pop('tenant_signup_email', None)
            return redirect('tenants:signup')
        if pending.otp_expires_at <= timezone.now():
            pending.delete()
            request.session.pop('tenant_signup_email', None)
            return _signup_page(request, error='That verification request expired. Please start signup again.')
        if pending.attempts >= OTP_MAX_ATTEMPTS:
            pending.delete()
            request.session.pop('tenant_signup_email', None)
            return _signup_page(request, error='Too many incorrect codes. Please start signup again.')
        if not check_password(form.cleaned_data['code'], pending.otp_hash):
            pending.attempts += 1
            pending.save(update_fields=['attempts'])
            if pending.attempts >= OTP_MAX_ATTEMPTS:
                pending.delete()
                request.session.pop('tenant_signup_email', None)
                return _signup_page(request, error='Too many incorrect codes. Please start signup again.')
            return _verification_page(request, error='That code is not valid. Check it and try again.', form=form)

        try:
            tenant, owner = _create_tenant_owner(
                pending.email,
                pending.owner_name,
                pending.business_name,
                password_hash=pending.password_hash,
            )
        except ValueError:
            logger.info('Verified tenant signup could not be completed because the email is already in use.')
            pending.delete()
            request.session.pop('tenant_signup_email', None)
            return _signup_page(request, error='An account already uses this email. Please sign in instead.')
        pending.delete()

    request.session.pop('tenant_signup_email', None)
    login(request, owner, backend='django.contrib.auth.backends.ModelBackend')
    _notify_tenant_welcome(request, tenant, owner)
    return redirect(_tenant_dashboard_url(request, tenant))


def _begin_google_auth(request, flow, tenant_slug='', business_name=''):
    if not _google_oauth_enabled():
        if flow == 'signup':
            return _signup_page(
                request,
                error='Google signup is not configured yet. Use email signup or contact support.',
                status=503,
            )
        return render(request, 'core/login.html', {
            'error': 'Google sign-in is not configured yet.',
            'google_oauth_enabled': False,
            'google_client_id': '',
        }, status=503)
    if flow == 'signup' and not _email_delivery_available():
        return _signup_page(
            request,
            error='Email delivery must be configured before a tenant can be created.',
            status=503,
        )
    if not settings.PLATFORM_BASE_DOMAIN:
        if flow == 'signup':
            return _signup_page(
                request,
                error='Google signup is not available until the platform domain is configured.',
                status=503,
            )
        return render(request, 'core/login.html', {
            'error': 'Google sign-in is unavailable until the platform domain is configured.',
            'google_oauth_enabled': False,
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=503)

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode('ascii')).digest(),
    ).rstrip(b'=').decode('ascii')
    request.session['tenant_google_auth'] = {
        'state': state,
        'code_verifier': code_verifier,
        'flow': flow,
        'business_name': business_name,
        'tenant_slug': tenant_slug,
        'issued_at': int(time.time()),
    }
    scheme = 'https' if request.is_secure() else 'http'
    redirect_uri = f'{scheme}://{settings.PLATFORM_BASE_DOMAIN}{reverse("tenants:google_callback")}'
    query = urlencode({
        'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': 'openid email profile',
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
        'prompt': 'select_account',
    })
    return redirect(f'https://accounts.google.com/o/oauth2/v2/auth?{query}')


@require_POST
def signup_with_google(request):
    form = TenantBusinessNameForm(request.POST)
    if not form.is_valid():
        return _signup_page(
            request,
            form=TenantSignupForm(),
            business_form=form,
            status=400,
        )
    return _begin_google_auth(
        request,
        flow='signup',
        business_name=form.cleaned_data['business_name'].strip(),
    )


def _verify_google_one_tap_credential(credential):
    response = requests.get(
        'https://oauth2.googleapis.com/tokeninfo',
        params={'id_token': credential},
        timeout=(3, 10),
    )
    response.raise_for_status()
    profile = response.json()
    if not isinstance(profile, dict):
        raise ValueError('Google returned an invalid One Tap credential.')

    expires_at = profile.get('exp')
    email_verified = profile.get('email_verified')
    if profile.get('aud') != settings.GOOGLE_OAUTH_CLIENT_ID:
        raise ValueError('The One Tap credential has the wrong audience.')
    if profile.get('iss') not in ('accounts.google.com', 'https://accounts.google.com'):
        raise ValueError('The One Tap credential has the wrong issuer.')
    if not isinstance(expires_at, (int, str)):
        raise ValueError('The One Tap credential has no expiry.')
    try:
        expires_at = int(expires_at)
    except (TypeError, ValueError):
        raise ValueError('The One Tap credential has an invalid expiry.') from None
    if expires_at <= int(time.time()):
        raise ValueError('The One Tap credential has expired.')
    if email_verified not in (True, 'true', 'True'):
        raise ValueError('Google did not verify the One Tap email.')

    email = profile.get('email')
    name = profile.get('name') or profile.get('given_name') or ''
    if not isinstance(email, str) or not email.strip():
        raise ValueError('Google returned no verified email.')
    return (
        email.strip().lower(),
        str(name).strip() or email.strip(),
        _trusted_google_picture_url(profile.get('picture', '')),
    )


@require_POST
def google_one_tap(request):
    if not _google_oauth_enabled():
        if request.POST.get('flow') == 'login':
            return render(request, 'core/login.html', {
                'error': 'Google One Tap is not configured yet.',
                'google_oauth_enabled': False,
                'google_client_id': '',
            }, status=503)
        return _signup_page(
            request,
            error='Google One Tap is not configured yet.',
            status=503,
        )

    credential = request.POST.get('credential', '').strip()
    if not credential:
        message = (
            'Google did not send a sign-in credential. '
            'Please use the Continue with Google button to try again.'
        )
        if request.POST.get('flow') == 'login':
            return render(request, 'core/login.html', {
                'error': message,
                'google_oauth_enabled': True,
                'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            }, status=400)
        return _signup_page(request, error=message, status=400)

    try:
        email, owner_name, picture_url = _verify_google_one_tap_credential(credential)
    except ValueError as error:
        logger.info('Google One Tap credential was rejected: %s', error)
        if request.POST.get('flow') == 'login':
            return render(request, 'core/login.html', {
                'error': 'Google could not verify this account. Please try again.',
                'google_oauth_enabled': True,
                'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            }, status=400)
        return _signup_page(
            request,
            error='Google could not verify this account. Please try again.',
            status=400,
        )
    except requests.RequestException:
        logger.exception('Google One Tap verification request failed')
        if request.POST.get('flow') == 'login':
            return render(request, 'core/login.html', {
                'error': 'Google is temporarily unavailable. Please try again.',
                'google_oauth_enabled': True,
                'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            }, status=502)
        return _signup_page(
            request,
            error='Google is temporarily unavailable. Please try again.',
            status=502,
        )

    if request.POST.get('flow') == 'signup':
        business_name = request.POST.get('business_name', '').strip()
        if not settings.PLATFORM_BASE_DOMAIN:
            return _signup_page(
                request,
                error='Tenant signup is unavailable until the platform domain is configured.',
                status=503,
            )
        if not _email_delivery_available():
            return _signup_page(
                request,
                error='Email delivery must be configured before a tenant can be created.',
                status=503,
            )
        try:
            tenant, owner = _create_tenant_owner(
                email,
                owner_name,
                business_name,
                google_picture_url=picture_url,
            )
        except ValueError:
            return _signup_page(
                request,
                error='This email already has an account. Sign in to your existing tenant instead.',
                status=400,
            )
        login(request, owner, backend='django.contrib.auth.backends.ModelBackend')
        _notify_tenant_welcome(request, tenant, owner)
        return redirect(_tenant_dashboard_url(request, tenant))

    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        return render(request, 'core/login.html', {
            'error': 'Tenant portal not found.',
            'google_oauth_enabled': True,
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=404)
    user = User._base_manager.filter(email__iexact=email, is_staff_account=True).first()
    if (
        tenant.status not in (Tenant.Status.TRIAL, Tenant.Status.ACTIVE)
        or user is None
        or not TenantMembership.objects.filter(
            tenant=tenant,
            user=user,
            is_active=True,
        ).exists()
    ):
        return render(request, 'core/login.html', {
            'error': 'This Google account does not have access to this tenant portal.',
            'google_oauth_enabled': True,
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=403)
    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    if picture_url and user.google_picture_url != picture_url:
        user.google_picture_url = picture_url
        user.save(update_fields=['google_picture_url'])
    return redirect(_tenant_dashboard_url(request, tenant))


@require_GET
def login_with_google(request):
    tenant = getattr(request, 'tenant', None) or resolve_tenant_host(request.get_host())
    if tenant is None:
        return render(request, 'core/login.html', {
            'error': 'Tenant portal not found. Open your business portal address.',
            'google_oauth_enabled': _google_oauth_enabled(),
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=404)
    return _begin_google_auth(
        request,
        flow='login',
        tenant_slug=tenant.slug,
    )


def _google_userinfo(request, code, code_verifier):
    scheme = 'https' if request.is_secure() else 'http'
    redirect_uri = f'{scheme}://{settings.PLATFORM_BASE_DOMAIN}{reverse("tenants:google_callback")}'
    token_response = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            'code': code,
            'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            'client_secret': settings.GOOGLE_OAUTH_CLIENT_SECRET,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
            'code_verifier': code_verifier,
        },
        timeout=(3, 10),
    )
    token_response.raise_for_status()
    token_payload = token_response.json()
    if not isinstance(token_payload, dict):
        raise ValueError('Google returned an invalid token response.')
    access_token = token_payload.get('access_token')
    if not access_token:
        raise ValueError('Google did not return an access token.')
    profile_response = requests.get(
        GOOGLE_USERINFO_URL,
        headers={'Authorization': f'Bearer {access_token}'},
        timeout=(3, 10),
    )
    profile_response.raise_for_status()
    profile = profile_response.json()
    if not isinstance(profile, dict):
        raise ValueError('Google returned an invalid profile response.')
    if profile.get('email_verified') is not True:
        raise ValueError('Google did not verify the email address.')
    email = profile.get('email')
    name = profile.get('name')
    if not isinstance(email, str) or not email.strip() or not isinstance(name, str):
        raise ValueError('Google returned an incomplete profile.')
    return (
        email.strip().lower(),
        name.strip(),
        _trusted_google_picture_url(profile.get('picture', '')),
    )


@require_GET
def google_callback(request):
    flow_state = request.session.pop('tenant_google_auth', None)
    if not isinstance(flow_state, dict):
        return _signup_page(request, error='Your Google signup session expired. Please try again.', status=400)
    sent_state = request.GET.get('state', '')
    stored_state = flow_state.get('state', '')
    code_verifier = flow_state.get('code_verifier', '')
    issued_at = flow_state.get('issued_at')
    if (
        not isinstance(stored_state, str)
        or not isinstance(code_verifier, str)
        or not isinstance(issued_at, int)
        or not sent_state
        or not secrets.compare_digest(sent_state, stored_state)
        or int(time.time()) - issued_at > 600
    ):
        return _google_flow_error(
            request,
            flow_state,
            'Google sign-in could not be verified. Please try again.',
        )
    if request.GET.get('error'):
        return _google_flow_error(request, flow_state, 'Google sign-in was cancelled. You can try again.')

    code = request.GET.get('code', '')
    if not code:
        return _google_flow_error(
            request,
            flow_state,
            'Google did not complete sign-in. Please try again.',
        )
    try:
        email, owner_name, picture_url = _google_userinfo(request, code, code_verifier)
    except ValueError as error:
        logger.info('Google OAuth profile was rejected: %s', error)
        return _google_flow_error(
            request,
            flow_state,
            'Google could not verify your account. Please try again.',
        )
    except requests.RequestException:
        logger.exception('Google OAuth verification failed')
        return _google_flow_error(
            request,
            flow_state,
            'Google is temporarily unavailable. Please try again.',
            status=502,
        )

    if flow_state.get('flow') == 'signup':
        business_name = flow_state.get('business_name', '')
        try:
            tenant, owner = _create_tenant_owner(
                email,
                owner_name,
                business_name,
                google_picture_url=picture_url,
            )
        except ValueError:
            return _signup_page(
                request,
                error='This email already has an account. Sign in to your existing tenant instead.',
                status=400,
            )
        except RuntimeError:
            return _signup_page(
                request,
                error='Tenant signup is unavailable until the platform domain is configured.',
                status=503,
            )
        login(request, owner, backend='django.contrib.auth.backends.ModelBackend')
        _notify_tenant_welcome(request, tenant, owner)
        return redirect(_tenant_dashboard_url(request, tenant))

    if flow_state.get('flow') != 'login':
        return _signup_page(request, error='Google sign-in could not be verified. Please try again.', status=400)

    tenant = Tenant.objects.filter(
        slug=flow_state.get('tenant_slug'),
        status__in=(Tenant.Status.TRIAL, Tenant.Status.ACTIVE),
    ).first()
    users = list(User._base_manager.filter(email__iexact=email, is_staff_account=True)[:2])
    user = users[0] if len(users) == 1 else None
    if (
        tenant is None
        or user is None
        or not TenantMembership.objects.filter(tenant=tenant, user=user, is_active=True).exists()
    ):
        return render(request, 'core/login.html', {
            'error': 'This Google account does not have access to this tenant portal.',
            'google_oauth_enabled': _google_oauth_enabled(),
            'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        }, status=403)
    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    if picture_url and user.google_picture_url != picture_url:
        user.google_picture_url = picture_url
        user.save(update_fields=['google_picture_url'])
    return redirect(_tenant_dashboard_url(request, tenant))
