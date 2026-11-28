import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.billing.models import Payment
from apps.packages.models import InternetPackage
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant


@override_settings(
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    SECURE_SSL_REDIRECT=False,
    MPESA_CALLBACK_URL='https://logicisp.test/api/mpesa/callback/',
)
class TenantCollectionCallbackTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Collection ISP',
            slug='collection-isp',
            primary_domain='collection-isp.logicisp.test',
        )
        with tenant_context(self.tenant):
            self.package = InternetPackage.objects.create(
                name='Daily access',
                price=100,
                duration=1,
            )

    @patch(
        'apps.billing.views.mpesa.stk_push',
        return_value={
            'CheckoutRequestID': 'tenant-checkout-1',
            'MerchantRequestID': 'tenant-merchant-1',
        },
    )
    def test_shared_daraja_account_uses_tenant_callback_host(self, stk_push):
        response = self.client.post(
            reverse('billing:initiate_purchase', args=[self.package.pk]),
            {'phone_number': '0712345678'},
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            stk_push.call_args.kwargs['callback_url'],
            'https://collection-isp.logicisp.test/api/mpesa/callback/',
        )

        payment = Payment.objects.get(checkout_request_id='tenant-checkout-1')
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'tenant-checkout-1',
                    'ResultCode': 1032,
                    'ResultDesc': 'Request cancelled by user',
                },
            },
        }
        callback_response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(callback_response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CANCELLED)
