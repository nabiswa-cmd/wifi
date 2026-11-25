from django.urls import path
from apps.billing.platform_views import checkout_platform_plan, tenant_subscription_portal
from apps.platform.flags import feature_required
from apps.mikrotik.views import (
    download_router_agent, download_router_hotspot_login, router_setup,
    rotate_router_agent_token,
)
from apps.core.portal_views import customer_portal_builder
from . import views

app_name = 'core'
shareholders_enabled = feature_required('SHAREHOLDERS')

urlpatterns = [
    path('login/', views.admin_login, name='admin_login'),
    path('team/', views.team_management, name='team'),
    path('team/<int:membership_id>/update/', views.update_team_member, name='update_team_member'),
    path(
        'team/set-password/<uidb64>/<token>/',
        views.staff_set_password,
        name='staff_set_password',
    ),
    path('revenue/login/', shareholders_enabled(views.shareholder_login), name='shareholder_login'),
    path('logout/', views.logout_view, name='logout'),
    path('', views.dashboard, name='dashboard'),
    path('dashboard/live-usage/', views.live_usage_snapshot, name='live_usage'),
    path('billing/', tenant_subscription_portal, name='platform_billing'),
    path('billing/checkout/<int:plan_id>/', checkout_platform_plan, name='platform_billing_checkout'),
    path('revenue/', shareholders_enabled(views.revenue_dashboard), name='revenue_dashboard'),
    path('my-transactions/', shareholders_enabled(views.my_transactions), name='my_transactions'),
    path('finance/', shareholders_enabled(views.finance), name='finance'),
    path('finance/adjust/', shareholders_enabled(views.add_wallet_adjustment), name='add_wallet_adjustment'),
    path('revenue/subscribe/', shareholders_enabled(views.subscribe_new_period), name='subscribe_new_period'),
    path('revenue/pay-all/', shareholders_enabled(views.pay_all_shareholders), name='pay_all_shareholders'),
    path('revenue/total-capital/', shareholders_enabled(views.update_total_capital), name='update_total_capital'),
    path('revenue/subscription-cost/', shareholders_enabled(views.update_subscription_cost), name='update_subscription_cost'),
    path('revenue/withdrawals/request/', shareholders_enabled(views.request_withdrawal), name='request_withdrawal'),
    path('revenue/withdrawals/<int:request_id>/decide/', shareholders_enabled(views.decide_withdrawal), name='decide_withdrawal'),
    path('revenue/shares/request/', shareholders_enabled(views.request_share_increase), name='request_share_increase'),
    path('revenue/shares/<int:request_id>/decide/', shareholders_enabled(views.decide_share_increase), name='decide_share_increase'),
    path('account/', views.my_account, name='my_account'),
    path('settlement-details/', views.tenant_payout_settings, name='tenant_payout_settings'),
    path('shareholders/activity/', shareholders_enabled(views.shareholder_activity), name='shareholder_activity'),
    path('payments/', views.payment_management, name='payments'),
    path('customers/', views.customer_list, name='customer_list'),
    path('connections/', views.connections, name='connections'),
    path('routers/', router_setup, name='router_setup'),
    path('routers/agent/download/', download_router_agent, name='download_router_agent'),
    path('routers/<int:router_id>/hotspot-login/', download_router_hotspot_login, name='download_router_hotspot_login'),
    path('routers/<int:router_id>/rotate-agent-token/', rotate_router_agent_token, name='rotate_router_agent_token'),
    path('portal/', customer_portal_builder, name='portal_builder'),
    path('connections/<int:subscription_id>/connect/', views.connection_connect, name='connection_connect'),
    path('connections/<int:subscription_id>/disconnect/', views.connection_disconnect, name='connection_disconnect'),
    path('subscriptions/', views.subscription_management, name='subscriptions'),
    path('subscriptions/<int:subscription_id>/add-time/', views.add_subscription_time, name='add_subscription_time'),
    path('subscriptions/time-adjustments/', views.time_adjustments_log, name='time_adjustments_log'),
    path('subscriptions/time-adjustments/request-more/', views.request_more_time_adjustments, name='request_more_time_adjustments'),
    path('subscriptions/time-adjustments/requests/', views.time_adjustment_requests_admin, name='time_adjustment_requests_admin'),
    path('subscriptions/time-adjustments/requests/<int:request_id>/decide/', views.decide_time_adjustment_request, name='decide_time_adjustment_request'),
    path('packages/', views.package_management, name='packages'),
    path('packages/<int:package_id>/price/', views.update_package_price, name='update_package_price'),
    path('usage/', views.fup_monitor, name='fup_monitor'),
    path('loyalty/', views.loyalty_overview, name='loyalty'),
    path('vouchers/', views.voucher_management, name='vouchers'),
    path('vouchers/<int:batch_id>/approve/', views.approve_voucher_batch, name='approve_voucher_batch'),
    path('vouchers/approvals/', views.voucher_approvals_admin, name='voucher_approvals_admin'),
    path('revenue/withdrawals/', shareholders_enabled(views.withdrawal_requests_admin), name='withdrawal_requests_admin'),
    path('email/compose/', shareholders_enabled(views.compose_email), name='compose_email'),
    path('feedback/submit/', views.submit_feedback, name='submit_feedback'),
    path('feedback/', views.feedback_list, name='feedback_list'),
    path('feedback/<int:feedback_id>/toggle-contacted/', views.toggle_feedback_contacted, name='toggle_feedback_contacted'),
]
