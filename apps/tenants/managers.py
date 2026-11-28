from django.db import models

from .context import get_current_tenant


class TenantScopedQuerySet(models.QuerySet):
    def create(self, **kwargs):
        tenant = get_current_tenant()
        if tenant is not None:
            kwargs['tenant'] = tenant
        return super().create(**kwargs)

    def bulk_create(self, objs, **kwargs):
        tenant = get_current_tenant()
        if tenant is not None:
            for obj in objs:
                obj.tenant = tenant
        return super().bulk_create(objs, **kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        tenant = get_current_tenant()
        if tenant is not None:
            if 'tenant' in fields or 'tenant_id' in fields:
                raise ValueError('Tenant ownership cannot be changed through a scoped queryset.')
            if any(obj.tenant_id != tenant.pk for obj in objs):
                raise ValueError('Records outside the active tenant cannot be updated.')
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def update(self, **kwargs):
        if get_current_tenant() is not None and ('tenant' in kwargs or 'tenant_id' in kwargs):
            raise ValueError('Tenant ownership cannot be changed through a scoped queryset.')
        return super().update(**kwargs)


class TenantScopedManager(models.Manager.from_queryset(TenantScopedQuerySet)):
    def get_queryset(self):
        queryset = super().get_queryset()
        tenant = get_current_tenant()
        if tenant is not None:
            return queryset.filter(tenant=tenant)
        return queryset
