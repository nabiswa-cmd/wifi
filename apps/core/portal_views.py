from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render

from apps.core.models import AuditLog, CustomerPortalConfiguration
from apps.core.portal_forms import CustomerPortalConfigurationForm
from apps.tenants.roles import staff_role_name


@login_required(login_url='core:admin_login')
def customer_portal_builder(request):
    if staff_role_name(request.user, request.tenant) not in ('ADMIN', 'SUPER_ADMIN'):
        return HttpResponseForbidden('Only tenant administrators can manage the customer portal.')

    configuration, _ = CustomerPortalConfiguration.objects.get_or_create(
        tenant=request.tenant,
    )
    if request.method == 'POST':
        form = CustomerPortalConfigurationForm(
            request.POST,
            request.FILES,
            instance=configuration,
        )
        if form.is_valid():
            configuration = form.save(commit=False)
            configuration.tenant = request.tenant
            configuration.save()
            if request.POST.get('action') == 'publish':
                configuration.publish()
                AuditLog.objects.create(
                    actor=request.user,
                    action='portal.configuration.published',
                    object_type='CustomerPortalConfiguration',
                    object_id=str(configuration.pk),
                )
                messages.success(request, 'Customer portal published.')
            else:
                messages.success(request, 'Draft saved. Customers still see the published version.')
            return redirect('core:portal_builder')
    else:
        form = CustomerPortalConfigurationForm(instance=configuration)

    return render(request, 'core/portal_builder.html', {
        'form': form,
        'configuration': configuration,
    })
