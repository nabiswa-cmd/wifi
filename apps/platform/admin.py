from django.contrib import admin

from .models import (
    FeatureFlag,
    PlatformAccessGrant,
    PlatformAuditEvent,
    PlatformStaff,
    TenantFeatureOverride,
)


class PlatformOwnerOnlyAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(PlatformStaff)
class PlatformStaffAdmin(PlatformOwnerOnlyAdmin):
    list_display = ('user', 'role', 'is_active', 'totp_enabled', 'created_at')
    list_filter = ('role', 'is_active', 'totp_enabled')
    search_fields = ('user__username', 'user__email')
    fields = ('user', 'role', 'is_active', 'totp_enabled', 'created_at', 'updated_at')
    readonly_fields = ('totp_enabled', 'created_at', 'updated_at')

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.user.is_staff = True
        obj.user.is_staff_account = True
        obj.user.save(update_fields=['is_staff', 'is_staff_account'])
        super().save_model(request, obj, form, change)


@admin.register(FeatureFlag)
class FeatureFlagAdmin(PlatformOwnerOnlyAdmin):
    list_display = ('key', 'default_enabled', 'description', 'updated_at')
    search_fields = ('key', 'description')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(TenantFeatureOverride)
class TenantFeatureOverrideAdmin(PlatformOwnerOnlyAdmin):
    list_display = ('tenant', 'flag', 'enabled', 'updated_at')
    list_filter = ('flag', 'enabled')
    search_fields = ('tenant__name', 'tenant__slug', 'flag__key')
    readonly_fields = ('updated_at',)


@admin.register(PlatformAccessGrant)
class PlatformAccessGrantAdmin(PlatformOwnerOnlyAdmin):
    list_display = ('actor', 'tenant', 'reason', 'created_at', 'expires_at', 'ended_at')
    list_filter = ('created_at', 'expires_at', 'ended_at')
    search_fields = ('actor__username', 'tenant__name', 'reason')
    readonly_fields = tuple(field.name for field in PlatformAccessGrant._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and request.method in ('GET', 'HEAD')

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlatformAuditEvent)
class PlatformAuditEventAdmin(PlatformOwnerOnlyAdmin):
    list_display = ('created_at', 'actor', 'action', 'target_tenant', 'reason')
    list_filter = ('action', 'created_at')
    search_fields = ('actor__username', 'target_tenant__name', 'reason')
    readonly_fields = tuple(field.name for field in PlatformAuditEvent._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and request.method in ('GET', 'HEAD')

    def has_delete_permission(self, request, obj=None):
        return False
