from functools import wraps

from django.http import Http404

from .services import feature_enabled


def feature_required(key):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not feature_enabled(getattr(request, 'tenant', None), key):
                if key == 'SHAREHOLDERS' and view.__name__ == 'revenue_dashboard':
                    from apps.tenants.roles import staff_role_name
                    if staff_role_name(getattr(request, 'user', None)) == 'SUPER_ADMIN':
                        return view(request, *args, **kwargs)
                raise Http404
            return view(request, *args, **kwargs)

        wrapped.required_feature = key
        return wrapped
    return decorator


def tenant_feature_states(tenant):
    from .models import FeatureFlag, TenantFeatureOverride

    flags = list(FeatureFlag.objects.all())
    overrides = dict(
        TenantFeatureOverride.objects.filter(
            tenant=tenant,
            flag__in=flags,
        ).values_list('flag_id', 'enabled')
    )
    return {
        flag.key: overrides.get(flag.pk, flag.default_enabled)
        for flag in flags
    }
