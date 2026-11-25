from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render

from apps.core.models import AuditLog, CustomerPortalConfiguration, SystemSettings
from apps.core.portal_forms import CustomerPortalConfigurationForm
from apps.tenants.roles import staff_role_name


@login_required(login_url='core:admin_login')
def customer_portal_builder(request):
    if staff_role_name(request.user, request.tenant) not in ('ADMIN', 'SUPER_ADMIN'):
        return HttpResponseForbidden('Only tenant administrators can manage the customer portal.')

    branding, _ = SystemSettings.objects.get_or_create(
        tenant=request.tenant,
        defaults={'business_name': request.tenant.name or 'My ISP'},
    )
    configuration, _ = CustomerPortalConfiguration.objects.get_or_create(
        tenant=request.tenant,
        defaults={
            'draft_business_name': branding.business_name,
            'draft_support_phone': branding.phone_number,
            'draft_support_email': branding.email,
            'draft_support_info': branding.support_info,
            'draft_location': branding.location,
        },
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
                branding.business_name = (
                    configuration.draft_business_name.strip()
                    or branding.business_name
                    or request.tenant.name
                    or 'My ISP'
                )
                branding.phone_number = configuration.draft_support_phone.strip()
                branding.email = configuration.draft_support_email.strip()
                branding.support_info = configuration.draft_support_info.strip()
                branding.location = configuration.draft_location.strip()
                if configuration.draft_logo:
                    branding.logo = configuration.draft_logo
                branding.save(update_fields=[
                    'business_name', 'phone_number', 'email', 'support_info',
                    'location', 'logo', 'updated_at',
                ])
                if request.tenant.name != branding.business_name:
                    request.tenant.name = branding.business_name
                    request.tenant.save(update_fields=['name', 'updated_at'])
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
        form = CustomerPortalConfigurationForm(
            instance=configuration,
            initial={
                'draft_business_name': configuration.draft_business_name or branding.business_name,
                'draft_support_phone': configuration.draft_support_phone or branding.phone_number,
                'draft_support_email': configuration.draft_support_email or branding.email,
                'draft_support_info': configuration.draft_support_info or branding.support_info,
                'draft_location': configuration.draft_location or branding.location,
            },
        )

    return render(request, 'core/portal_builder.html', {
        'form': form,
        'configuration': configuration,
        'branding': branding,
    })
