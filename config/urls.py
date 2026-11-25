from django.urls import path, include
from django.conf import settings
from django.views.static import serve as serve_media
from apps.platform.public_views import marketing_home
from apps.sms.views import sms_mpesa_callback

urlpatterns = [
    path('', marketing_home, name='marketing_home'),
    path('admin-portal/sms/', include('apps.sms.urls')),
    path('billing/sms/callback/', sms_mpesa_callback, name='sms_mpesa_callback'),
    path('admin-portal/', include('apps.core.urls')),  # Branded staff dashboard (Section 20)
    path('api/', include('api.urls')),                # DRF API surface (Section 30)
    path('billing/', include('apps.billing.urls')),    # Purchase flow (Section 9/10/11)
    path('points/', include('apps.loyalty.urls')),       # Loyalty points (customer-facing)
    path('vouchers/', include('apps.vouchers.urls')),   # Voucher redemption (Section 19)
    path('', include('apps.tenants.urls')),
    path('', include('apps.customers.urls')),          # Customer-facing captive portal (Section 9)
]

if settings.DEBUG:
    urlpatterns.append(
        path('media/<path:path>', serve_media, {'document_root': settings.MEDIA_ROOT}),
    )
