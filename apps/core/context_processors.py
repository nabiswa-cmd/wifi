from django.conf import settings

from .models import SystemSettings
from apps.tenants.roles import staff_role_name


def branding(request):
    """Injects SystemSettings into every template context so business
    name/logo/etc. are never hard-coded (Section 4)."""
    if getattr(request, 'is_platform_host', False):
        return {}
    return {'branding': SystemSettings.load()}


def feedback_badge(request):
    """
    Un-contacted customer-feedback count, shown as a small badge next to
    the "Customer Feedback" sidebar link (admin_base.html) so the Main
    Admin/Shareholders notice new messages without opening the page.
    Cheap count() query, and only ever runs for the staff/shareholder
    accounts that can actually see that link.
    """
    if getattr(request, 'is_platform_host', False):
        return {}
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}
    if staff_role_name(user) not in ('SUPER_ADMIN', 'SHAREHOLDER'):
        return {}
    from .models import CustomerFeedback
    return {'feedback_new_count': CustomerFeedback.objects.filter(is_contacted=False).count()}


def admin_action_badges(request):
    """
    Pending-count badges for the Main-Admin-only sidebar links: Withdrawal
    Requests and Voucher Approvals now live on their own pages (moved out
    of Revenue/Vouchers), so these badges are what tells the Company
    something needs a decision without having to click in first.
    """
    if getattr(request, 'is_platform_host', False):
        return {}
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}
    if staff_role_name(user) != 'SUPER_ADMIN':
        return {}
    from apps.billing.models import WithdrawalRequest
    from apps.core.models import TimeAdjustmentRequest
    from apps.vouchers.models import VoucherBatch
    return {
        'pending_time_requests_count': TimeAdjustmentRequest.objects.filter(
            status=TimeAdjustmentRequest.Status.PENDING
        ).count(),
        'pending_withdrawals_count': WithdrawalRequest.objects.filter(
            status=WithdrawalRequest.Status.PENDING
        ).count(),
        'pending_voucher_batches_count': VoucherBatch.objects.filter(
            approval_status=VoucherBatch.ApprovalStatus.PENDING
        ).count(),
    }


def tenant_shareholder(request):
    if getattr(request, 'is_platform_host', False):
        return {}
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}
    from apps.billing.models import Shareholder

    return {'tenant_shareholder': Shareholder.objects.filter(user=user).first()}


def tenant_features(request):
    if getattr(request, 'is_platform_host', False):
        return {'tenant_features': {}, 'tenant_role': None}
    tenant = getattr(request, 'tenant', None)
    if tenant is None:
        return {
            'tenant_features': {},
            'platform_admin_host': settings.PLATFORM_ADMIN_HOST,
            'tenant_role': None,
        }
    from apps.platform.flags import tenant_feature_states

    return {
        'tenant_features': tenant_feature_states(tenant),
        'platform_admin_host': settings.PLATFORM_ADMIN_HOST,
        'tenant_role': staff_role_name(getattr(request, 'user', None), tenant),
    }
