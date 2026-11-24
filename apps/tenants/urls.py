from django.urls import path

from . import views

app_name = 'tenants'

urlpatterns = [
    path('signup/', views.signup, name='signup'),
    path('admin-portal/business-profile/', views.business_profile, name='business_profile'),
    path('signup/verify/', views.verify_signup_email, name='signup_verify'),
    path('signup/google/', views.signup_with_google, name='signup_google'),
    path('signup/google/callback/', views.google_callback, name='google_callback'),
    path('auth/google/one-tap/', views.google_one_tap, name='google_one_tap'),
    path('login/google/', views.login_with_google, name='google_login'),
]
