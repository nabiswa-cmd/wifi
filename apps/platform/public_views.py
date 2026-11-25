from django.shortcuts import render
from django.views.decorators.http import require_GET


@require_GET
def marketing_home(request):
    if not getattr(request, 'is_platform_host', False):
        from apps.customers.views import landing

        return landing(request)
    return render(request, 'platform/marketing_home.html')


@require_GET
def privacy_policy(request):
    return render(request, 'platform/privacy.html', {
        'page_title': 'Privacy Policy',
        'page_description': 'Learn how LOGIC ISP processes account, customer, payment, and service information.',
    })


@require_GET
def terms_of_service(request):
    return render(request, 'platform/terms.html', {
        'page_title': 'Terms of Service',
        'page_description': 'The terms for using the LOGIC ISP billing and customer-management platform.',
    })
