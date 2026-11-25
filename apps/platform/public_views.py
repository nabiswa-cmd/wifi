from django.shortcuts import render
from django.views.decorators.http import require_GET


@require_GET
def marketing_home(request):
    if not getattr(request, 'is_platform_host', False):
        from apps.customers.views import landing

        return landing(request)
    return render(request, 'platform/marketing_home.html')
