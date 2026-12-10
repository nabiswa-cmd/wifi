from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage
from django.shortcuts import render, redirect
from django.contrib.auth import authenticate, login

from apps.packages.models import InternetPackage
from apps.core.rate_limits import is_rate_limited


def landing(request):
    """
    The captive-portal landing page (Section 9): shows active, database-driven
    packages. No prices/durations are ever hard-coded into the template.

    When MikroTik's hotspot login.html redirects an unauthenticated device
    here, it appends `?mac=<device mac>&link=<router's own login URL>` to
    this page's URL. Those two values let connect_customer_device() bypass
    this exact device by MAC once payment succeeds.
    """
    packages = InternetPackage.objects.filter(is_active=True).order_by('display_order')
    from apps.core.models import CustomerPortalConfiguration
    configuration = CustomerPortalConfiguration.objects.filter(
        tenant=request.tenant,
    ).first()
    published_portal = dict(configuration.published_snapshot) if configuration else {}
    logo_name = published_portal.pop('logo_name', '')
    published_portal['logo_url'] = default_storage.url(logo_name) if logo_name else ''
    light_background_image_name = published_portal.pop('light_background_image_name', '')
    legacy_background_image_name = published_portal.pop('background_image_name', '')
    light_background_image_name = light_background_image_name or legacy_background_image_name
    dark_background_image_name = published_portal.pop('dark_background_image_name', '')
    published_portal['light_background_image_url'] = (
        default_storage.url(light_background_image_name) if light_background_image_name else ''
    )
    published_portal['dark_background_image_url'] = (
        default_storage.url(dark_background_image_name) if dark_background_image_name else ''
    )
    try:
        from apps.loyalty.models import LoyaltyConfig
        from apps.loyalty.services import plain_decimal
        loyalty_config = LoyaltyConfig.load()
        loyalty_enabled = loyalty_config.enabled
        loyalty_ksh_per_point = plain_decimal(loyalty_config.ksh_per_point)
    except Exception:  # noqa: BLE001 - the portal must load even if loyalty isn't migrated yet
        loyalty_enabled, loyalty_ksh_per_point = False, ''
    return render(request, 'customers/landing.html', {
        'loyalty_enabled': loyalty_enabled,
        'loyalty_ksh_per_point': loyalty_ksh_per_point,
        'is_customer_portal_landing': True,
        'packages': packages,
        'published_portal': published_portal,
        'hotspot_mac': request.GET.get('mac', ''),
        'hotspot_link_login': request.GET.get('link', ''),
    })


def customer_login(request):
    if request.method == 'POST':
        ip_limited = is_rate_limited(request, 'customer-login-ip', 60, 900)
        identity_limited = is_rate_limited(
            request,
            'customer-login-identity',
            10,
            900,
            subject=(request.POST.get('username') or '').strip().casefold(),
        )
        if ip_limited or identity_limited:
            return render(request, 'customers/login.html', {
                'error': 'Too many sign-in attempts. Try again in 15 minutes.',
            }, status=429)
        user = authenticate(
            request,
            username=request.POST.get('username'),
            password=request.POST.get('password'),
        )
        if user is not None:
            login(request, user)
            return redirect('customers:dashboard')
        return render(request, 'customers/login.html', {'error': 'Invalid credentials'})
    return render(request, 'customers/login.html')


@login_required(login_url='customers:login')
def customer_dashboard(request):
    """
    Section 27: current package, remaining time, session, devices, payment
    history  all read from the billing models, never inferred client-side.
    """
    customer = getattr(request.user, 'customer_profile', None)
    context = {'customer': customer}
    if customer:
        context['active_subscription'] = customer.subscriptions.filter(status='ACTIVE').order_by('-expiry_time').first()
        context['payments'] = customer.payments.order_by('-created_at')[:10]
        context['devices'] = customer.devices.filter(is_active=True)
        context['active_session'] = customer.sessions.filter(status='ACTIVE').first()
    return render(request, 'customers/dashboard.html', context)


def payment_success(request):
    return render(request, 'customers/payment_result.html', {'success': True})


def payment_failed(request):
    return render(request, 'customers/payment_result.html', {'success': False})
