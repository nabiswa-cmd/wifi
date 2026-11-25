import json

from django.test import Client, TestCase, override_settings

from apps.tenants.models import Tenant


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
)
class SuspendedTenantPortalTests(TestCase):
    """A suspended tenant's customer portal is off: nobody can pay, buy or reconnect."""

    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Quiet ISP', slug='quiet-isp', primary_domain='quiet-isp.logicisp.test',
            status=Tenant.Status.SUSPENDED,
        )
        self.host = {'HTTP_HOST': self.tenant.primary_domain}
        self.client = Client()

    def test_portal_pages_show_a_neutral_notice_and_no_purchase_form(self):
        response = self.client.get('/', **self.host)
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, 'temporarily unavailable', status_code=503)
        self.assertNotContains(response, 'Pay', status_code=503)

    def test_purchase_reconnect_and_voucher_endpoints_are_blocked(self):
        for method, path in (
            ('post', '/billing/buy/1/'),
            ('post', '/billing/reconnect/'),
            ('get', '/billing/payment/1/status/'),
            ('post', '/vouchers/redeem/'),
        ):
            response = getattr(self.client, method)(path, **self.host)
            self.assertEqual(response.status_code, 503, f'{method.upper()} {path}')

    def test_an_in_flight_mpesa_callback_is_still_recorded_not_dropped(self):
        response = self.client.post(
            '/api/mpesa/callback/', data=json.dumps({'nonsense': True}),
            content_type='application/json', **self.host,
        )
        # Reaches the callback handler (which rejects the bad body) instead of the 503 notice.
        self.assertEqual(response.status_code, 400)

    def test_active_tenant_portal_is_unaffected(self):
        Tenant.objects.filter(pk=self.tenant.pk).update(status=Tenant.Status.ACTIVE)
        self.assertEqual(self.client.get('/', **self.host).status_code, 200)
