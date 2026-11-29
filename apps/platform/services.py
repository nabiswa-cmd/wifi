from datetime import timedelta

from django.db import transaction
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
