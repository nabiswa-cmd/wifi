from .context import get_current_tenant
from .models import Tenant, TenantMembership


def staff_role_name(user, tenant=None):
    profile = getattr(user, 'staff_profile', None)
    if profile is None or not profile.is_active_staff:
        return None

    tenant = tenant or get_current_tenant()
    if tenant is None:
        return profile.role.name

    membership = TenantMembership.objects.filter(
        user=user, tenant=tenant,
    ).select_related('role').first()
    if membership:
        return membership.role.name if membership.is_active else None

    if Tenant.objects.exclude(status=Tenant.Status.CLOSED).count() == 1:
        return profile.role.name
    return None
