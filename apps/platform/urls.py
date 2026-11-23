from django.urls import path

from . import views


app_name = 'platform'

urlpatterns = [
    path('login/', views.platform_login, name='login'),
    path('logout/', views.platform_logout, name='logout'),
    path('mfa/setup/', views.mfa_setup, name='mfa_setup'),
    path('mfa/setup/verify/', views.mfa_setup_verify, name='mfa_setup_verify'),
    path('mfa/verify/', views.mfa_verify, name='mfa_verify'),
    path('mfa/verify/submit/', views.mfa_verify_code, name='mfa_verify_code'),
    path('access/stop/', views.stop_access, name='stop_access'),
    path('tenants/', views.dashboard, name='dashboard'),
    path('tenants/<int:tenant_id>/', views.tenant_detail, name='tenant_detail'),
    path('tenants/<int:tenant_id>/delete/', views.delete_tenant, name='delete_tenant'),
    path('tenants/<int:tenant_id>/access/start/', views.start_access, name='start_access'),
    path('features/', views.feature_flags, name='feature_flags'),
    path('features/<int:flag_id>/default/', views.update_feature_flag, name='update_feature_flag'),
    path('features/<int:flag_id>/tenant/', views.update_tenant_feature, name='update_tenant_feature'),
    path('features/<int:flag_id>/tenant/<int:tenant_id>/reset/', views.reset_tenant_feature, name='reset_tenant_feature'),
    path('audit/', views.audit_events, name='audit_events'),
    path('', views.dashboard, name='home'),
]
