from django.urls import path

from . import views

app_name = 'sms'

urlpatterns = [
    path('', views.sms_home, name='home'),
    path('activate/', views.activate_sms, name='activate'),
    path('<int:message_id>/', views.sms_detail, name='detail'),
]
