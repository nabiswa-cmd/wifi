from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.tenants.models import Tenant

from .fields import EncryptedSecretField


class PlatformStaff(models.Model):
    class Role(models.TextChoices):
        OWNER = 'OWNER', 'Platform owner'
        OPERATIONS = 'OPERATIONS', 'Operations'
        FINANCE = 'FINANCE', 'Finance'
        SUPPORT = 'SUPPORT', 'Support'
        VIEWER = 'VIEWER', 'Read only'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='platform_staff',
    )
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.VIEWER)
    is_active = models.BooleanField(default=True)
    totp_secret = EncryptedSecretField(blank=True)
    totp_enabled = models.BooleanField(default=False)
    totp_last_step = models.BigIntegerField(default=-1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'platform_staff'

    def __str__(self):
        return f'{self.user} ({self.get_role_display()})'

    def has_permission(self, permission):
        role_permissions = {
            self.Role.OWNER: {'*'},
            self.Role.OPERATIONS: {
                'tenants.view',
                'tenants.manage',
                'tenants.support_access',
                'features.manage',
                'staff.view',
            },
            self.Role.FINANCE: {'tenants.view', 'billing.view'},
            self.Role.SUPPORT: {'tenants.view', 'tenants.support_access'},
            self.Role.VIEWER: {'tenants.view'},
        }
        allowed = role_permissions.get(self.role, set())
        return '*' in allowed or permission in allowed


class PlatformAuditEvent(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='platform_audit_events',
    )
    action = models.CharField(max_length=80, db_index=True)
    target_tenant = models.ForeignKey(
        Tenant,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='platform_audit_events',
    )
    target_model = models.CharField(max_length=100, blank=True)
    target_id = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'platform_audit_event'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['target_tenant', 'created_at'])]

    def __str__(self):
        return f'{self.action} by {self.actor_id or "system"} at {self.created_at}'


class PlatformAccessGrant(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='platform_access_grants',
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name='platform_access_grants',
    )
    reason = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'platform_access_grant'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['actor'],
                condition=Q(ended_at__isnull=True),
                name='unique_open_platform_access_per_staff',
            ),
        ]
        indexes = [models.Index(fields=['actor', 'expires_at', 'ended_at'])]

    @property
    def is_active(self):
        return self.ended_at is None and self.expires_at > timezone.now()


class FeatureFlag(models.Model):
    key = models.SlugField(max_length=64, unique=True)
    description = models.CharField(max_length=255, blank=True)
    default_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'platform_feature_flag'
        ordering = ['key']

    def __str__(self):
        return self.key


class TenantFeatureOverride(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='feature_overrides',
    )
    flag = models.ForeignKey(
        FeatureFlag,
        on_delete=models.CASCADE,
        related_name='tenant_overrides',
    )
    enabled = models.BooleanField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'platform_tenant_feature_override'
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'flag'],
                name='unique_tenant_feature_override',
            ),
        ]

    def __str__(self):
        return f'{self.tenant}: {self.flag.key}={self.enabled}'
