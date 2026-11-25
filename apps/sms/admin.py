from django.contrib import admin

from .models import SmsFeaturePayment, SmsFeaturePricing


@admin.register(SmsFeaturePricing)
class SmsFeaturePricingAdmin(admin.ModelAdmin):
    list_display = ('daily_price', 'updated_at')
    readonly_fields = ('updated_at',)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser and not SmsFeaturePricing.objects.exists()

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SmsFeaturePayment)
class SmsFeaturePaymentAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'amount', 'phone_number', 'status', 'activated_until', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('tenant__name', 'tenant__slug', 'phone_number', 'mpesa_receipt_number')
    readonly_fields = tuple(field.name for field in SmsFeaturePayment._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and request.method in ('GET', 'HEAD')

    def has_delete_permission(self, request, obj=None):
        return False
