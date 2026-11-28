from django.conf import settings
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet

from apps.accounts.models import StaffProfile

from .forms import TenantDarajaSettingsAdminForm
from .models import Tenant, TenantDarajaSettings, TenantMembership, TenantPayoutProfile


class TenantMembershipInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return

        users = set()
        has_active_admin = False
        for form in self.forms:
            data = getattr(form, 'cleaned_data', {})
            if not data or data.get('DELETE'):
                continue
            user = data.get('user')
            role = data.get('role')
            if user and user.pk in users:
                raise ValidationError('A user can only be assigned to this tenant once.')
            if user:
                users.add(user.pk)
            if data.get('is_active') and user and not user.is_active:
                raise ValidationError('Active tenant memberships require an active user account.')
            if data.get('is_active') and role and role.name in {'ADMIN', 'SUPER_ADMIN'}:
                has_active_admin = True

        if not has_active_admin:
            raise ValidationError('Add at least one active Admin or Super Admin to manage this tenant.')


class TenantMembershipInline(admin.TabularInline):
    model = TenantMembership
    fields = ('user', 'role', 'is_active')
    formset = TenantMembershipInlineFormSet
    extra = 1
    min_num = 1
    validate_min = True

    def has_add_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'slug', 'status', 'platform_commission_percent', 'portal_domain', 'created_at',
    )
    list_filter = ('status', 'country')
    search_fields = ('name', 'slug', 'primary_domain')
    inlines = [TenantMembershipInline]

    @admin.display(description='Portal domain')
    def portal_domain(self, obj):
        return obj.primary_domain or (
            f'{obj.slug}.{settings.PLATFORM_BASE_DOMAIN}' if settings.PLATFORM_BASE_DOMAIN else obj.slug
        )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return ('slug',) if obj else ()

    def save_model(self, request, obj, form, change):
        if not obj.primary_domain and settings.PLATFORM_BASE_DOMAIN:
            obj.primary_domain = f'{obj.slug}.{settings.PLATFORM_BASE_DOMAIN}'
        super().save_model(request, obj, form, change)

    def save_formset(self, request, form, formset, change):
        if formset.model is not TenantMembership:
            return super().save_formset(request, form, formset, change)

        memberships = formset.save(commit=False)
        for deleted in formset.deleted_objects:
            deleted.delete()
        for membership in memberships:
            membership.tenant = form.instance
            if membership.is_active:
                user = membership.user
                if not user.is_staff_account:
                    user.is_staff_account = True
                    user.save(update_fields=['is_staff_account'])
                profile, _ = StaffProfile.objects.get_or_create(
                    user=user,
                    defaults={'role': membership.role, 'is_active_staff': True},
                )
                if not profile.is_active_staff:
                    profile.is_active_staff = True
                    profile.save(update_fields=['is_active_staff', 'updated_at'])
            membership.save()
        formset.save_m2m()


@admin.register(TenantMembership)
class TenantMembershipAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'user', 'role', 'is_active', 'created_at')
    list_filter = ('tenant', 'role', 'is_active')
    search_fields = ('tenant__name', 'user__username', 'user__email')

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TenantDarajaSettings)
class TenantDarajaSettingsAdmin(admin.ModelAdmin):
    form = TenantDarajaSettingsAdminForm
    list_display = ('tenant', 'environment', 'account_type', 'shortcode', 'till_number', 'updated_at')
    list_filter = ('environment', 'account_type')
    search_fields = ('tenant__name', 'tenant__slug', 'shortcode')
    readonly_fields = ('updated_at',)
    fieldsets = (
        (None, {
            'fields': (
                'tenant', 'environment', 'account_type', 'shortcode', 'till_number',
                'consumer_key', 'clear_consumer_key',
                'consumer_secret', 'clear_consumer_secret',
                'passkey', 'clear_passkey',
            ),
            'description': (
                'These per-tenant credentials are encrypted at rest and staged for later use. '
                'Customer STK pushes currently use the platform Daraja settings.'
            ),
        }),
    )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(TenantPayoutProfile)
class TenantPayoutProfileAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'method', 'recipient_name', 'bank_name', 'updated_at')
    list_filter = ('method',)
    search_fields = ('tenant__name', 'tenant__slug', 'recipient_name', 'bank_name')
    readonly_fields = ('updated_at',)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser
