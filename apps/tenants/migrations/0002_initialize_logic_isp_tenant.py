from django.db import migrations


def create_existing_business_tenant(apps, schema_editor):
    Tenant = apps.get_model('tenants', 'Tenant')
    TenantMembership = apps.get_model('tenants', 'TenantMembership')
    SystemSettings = apps.get_model('core', 'SystemSettings')
    StaffProfile = apps.get_model('accounts', 'StaffProfile')

    settings = SystemSettings.objects.filter(pk=1).first()
    business_name = settings.business_name if settings else 'LOGIC ISP'
    tenant, _ = Tenant.objects.get_or_create(
        slug='logic-isp',
        defaults={
            'name': business_name,
            'currency': settings.currency if settings else 'KES',
            'timezone': settings.timezone if settings else 'Africa/Nairobi',
            'status': 'ACTIVE',
        },
    )

    for profile in StaffProfile.objects.select_related('user', 'role').iterator():
        TenantMembership.objects.get_or_create(
            tenant_id=tenant.pk,
            user_id=profile.user_id,
            defaults={'role_id': profile.role_id, 'is_active': profile.is_active_staff},
        )


class Migration(migrations.Migration):
    dependencies = [
        ('tenants', '0001_initial'),
        ('core', '0007_alter_systemsettings_business_name'),
        ('accounts', '0002_alter_role_name'),
    ]

    operations = [
        migrations.RunPython(create_existing_business_tenant, migrations.RunPython.noop),
    ]
