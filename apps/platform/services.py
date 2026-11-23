from datetime import timedelta

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models.deletion import CASCADE, ProtectedError, RestrictedError
from django.utils import timezone

from apps.billing.models import Payment
from apps.customers.models import Customer
from apps.mikrotik.models import MikroTikRouter
from apps.packages.models import InternetPackage
from apps.tenants.models import Tenant

from .models import (
    FeatureFlag,
    PlatformAccessGrant,
    PlatformAuditEvent,
    TenantFeatureOverride,
)


PLATFORM_ACCESS_MINUTES = 30


class TenantDeletionError(Exception):
    pass


def _tenant_data_deletion_order():
    tenant_models = set()
    for model in apps.get_models():
        if model._meta.abstract or model._meta.proxy:
            continue
        try:
            tenant_field = model._meta.get_field('tenant')
        except FieldDoesNotExist:
            continue
        if tenant_field.is_relation and tenant_field.remote_field.model is Tenant:
            tenant_models.add(model)

    dependencies = {model: set() for model in tenant_models}
    for model in tenant_models:
        for field in model._meta.concrete_fields:
            if (
                field.is_relation
                and (field.many_to_one or field.one_to_one)
                and field.remote_field.model in tenant_models
            ):
                dependencies[model].add(field.remote_field.model)

    incoming = {model: 0 for model in tenant_models}
    for parents in dependencies.values():
        for parent in parents:
            incoming[parent] += 1

    ready = sorted(
        (model for model, count in incoming.items() if count == 0),
        key=lambda model: model._meta.label_lower,
    )
    ordered = []
    while ready:
        model = ready.pop(0)
        ordered.append(model)
        for parent in sorted(
            dependencies[model],
            key=lambda item: item._meta.label_lower,
        ):
            incoming[parent] -= 1
            if incoming[parent] == 0:
                ready.append(parent)
                ready.sort(key=lambda item: item._meta.label_lower)
    if len(ordered) != len(tenant_models):
        raise TenantDeletionError(
            'Tenant data has a cyclic dependency and cannot be safely deleted.'
        )
    return ordered


def permanently_delete_tenant(request, tenant, confirmation):
    using = tenant._state.db or 'default'
    with transaction.atomic(using=using):
        tenant = Tenant.objects.using(using).select_for_update().get(pk=tenant.pk)
        if confirmation != tenant.slug:
            raise TenantDeletionError('The tenant slug changed; confirm the current slug and try again.')

        actor = request.user if request.user.is_authenticated else None
        PlatformAuditEvent.objects.using(using).create(
            actor=actor,
            action='tenant.deleted',
            target_tenant=tenant,
            target_model='Tenant',
            target_id=str(tenant.pk),
            reason='Permanently deleted by a platform owner.',
            metadata={
                'name': tenant.name,
                'slug': tenant.slug,
                'primary_domain': tenant.primary_domain or '',
            },
            ip_address=request.META.get('REMOTE_ADDR') or None,
        )

        user_model = get_user_model()
        try:
            for model in _tenant_data_deletion_order():
                records = model._base_manager.db_manager(using).filter(
                    tenant_id=tenant.pk,
                )
                user_cascade_fields = [
                    field
                    for field in model._meta.concrete_fields
                    if (
                        field.is_relation
                        and (field.many_to_one or field.one_to_one)
                        and field.remote_field.model is user_model
                        and field.remote_field.on_delete is CASCADE
                    )
                ]
                if any(not field.null for field in user_cascade_fields):
                    # Delete tenant links without cascading into shared user accounts.
                    records._raw_delete(using)
                    continue
                for field in user_cascade_fields:
                    records.update(**{field.name: None})
                records.delete()
            tenant.delete(using=using)
        except (ProtectedError, RestrictedError) as exc:
            raise TenantDeletionError(
                'Some related records prevent safe tenant deletion.'
            ) from exc


def feature_enabled(tenant, key):
    flag = FeatureFlag.objects.filter(key=key).first()
    if flag is None:
        return False
    if tenant is not None:
        override = TenantFeatureOverride.objects.filter(
            tenant=tenant,
            flag=flag,
        ).first()
        if override is not None:
            return override.enabled
    return flag.default_enabled


def log_platform_event(
    request,
    action,
    *,
    tenant=None,
    target_model='',
    target_id='',
    reason='',
    metadata=None,
):
    user = getattr(request, 'user', None)
    actor = user if user is not None and user.is_authenticated else None
    return PlatformAuditEvent.objects.create(
        actor=actor,
        action=action,
        target_tenant=tenant,
        target_model=target_model,
        target_id=str(target_id) if target_id else '',
        reason=reason,
        metadata=metadata or {},
        ip_address=request.META.get('REMOTE_ADDR') or None,
    )


@transaction.atomic
def start_tenant_access(request, tenant, reason):
    now = timezone.now()
    previous = PlatformAccessGrant.objects.select_for_update().filter(
        actor=request.user,
        ended_at__isnull=True,
    ).first()
    if previous:
        previous.ended_at = now
        previous.save(update_fields=['ended_at'])
        log_platform_event(
            request,
            'tenant.access.ended',
            tenant=previous.tenant,
            target_model='PlatformAccessGrant',
            target_id=previous.pk,
            reason='Replaced by a new support access session.',
        )

    grant = PlatformAccessGrant.objects.create(
        actor=request.user,
        tenant=tenant,
        reason=reason,
        expires_at=now + timedelta(minutes=PLATFORM_ACCESS_MINUTES),
    )
    log_platform_event(
        request,
        'tenant.access.started',
        tenant=tenant,
        target_model='PlatformAccessGrant',
        target_id=grant.pk,
        reason=reason,
        metadata={'expires_at': grant.expires_at.isoformat(), 'read_only': True},
    )
    return grant


@transaction.atomic
def end_tenant_access(request, grant, reason='Staff ended support access.'):
    locked = PlatformAccessGrant.objects.select_for_update().get(pk=grant.pk)
    if locked.ended_at is not None:
        return locked
    locked.ended_at = timezone.now()
    locked.save(update_fields=['ended_at'])
    log_platform_event(
        request,
        'tenant.access.ended',
        tenant=locked.tenant,
        target_model='PlatformAccessGrant',
        target_id=locked.pk,
        reason=reason,
    )
    return locked


def get_tenant_support_snapshot(request, grant):
    tenant = Tenant.objects.get(pk=grant.tenant_id)
    log_platform_event(
        request,
        'tenant.support_snapshot.viewed',
        tenant=tenant,
        target_model='Tenant',
        target_id=tenant.pk,
        reason=grant.reason,
        metadata={'grant_id': grant.pk},
    )
    return {
        'tenant': tenant,
        'customers': Customer.objects.filter(tenant=tenant).count(),
        'packages': InternetPackage.objects.filter(tenant=tenant).count(),
        'payments': Payment.objects.filter(tenant=tenant).count(),
        'routers': MikroTikRouter.objects.filter(tenant=tenant).count(),
    }


def set_feature_override(request, tenant, flag, enabled):
    override, _ = TenantFeatureOverride.objects.update_or_create(
        tenant=tenant,
        flag=flag,
        defaults={'enabled': enabled},
    )
    log_platform_event(
        request,
        'feature.override.updated',
        tenant=tenant,
        target_model='TenantFeatureOverride',
        target_id=override.pk,
        metadata={'flag': flag.key, 'enabled': enabled},
    )
    return override


def clear_feature_override(request, tenant, flag):
    override = TenantFeatureOverride.objects.filter(tenant=tenant, flag=flag).first()
    if override is None:
        return
    override_id = override.pk
    override.delete()
    log_platform_event(
        request,
        'feature.override.cleared',
        tenant=tenant,
        target_model='TenantFeatureOverride',
        target_id=override_id,
        metadata={'flag': flag.key},
    )
