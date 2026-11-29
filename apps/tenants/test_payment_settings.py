from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Role, StaffProfile, User
from apps.platform.test_utils import login_as_platform_owner

from .models import Tenant, TenantDarajaSettings, TenantMembership, TenantPayoutProfile


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    DARAJA_CREDENTIALS_KEY='test-daraja-encryption-key',
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
)
class TenantPaymentSettingsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Payment ISP',
            slug='payment-isp',
            primary_domain='payment-isp.logicisp.test',
        )
        self.admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        self.owner = User.objects.create_user(username='payment-owner', password='test-password')
        self.owner.is_staff_account = True
        self.owner.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=self.owner, role=self.admin_role)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=self.owner,
            role=self.admin_role,
        )
        self.client.force_login(self.owner)

    def test_tenant_admin_can_save_manual_settlement_details(self):
        response = self.client.get(
            reverse('core:tenant_payout_settings'),
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse('core:tenant_payout_settings'),
            {
                'method': TenantPayoutProfile.Method.MPESA,
                'recipient_name': 'Payment ISP Ltd',
                'destination': '254712345678',
                'bank_name': '',
                'notes': 'Send after monthly reconciliation.',
            },
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        profile = TenantPayoutProfile.objects.get(tenant=self.tenant)
        self.assertEqual(profile.destination, '254712345678')
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT destination FROM tenants_payoutprofile WHERE tenant_id = %s',
                [self.tenant.pk],
            )
            stored_destination = cursor.fetchone()[0]
        self.assertNotEqual(stored_destination, '254712345678')

    def test_non_admin_staff_cannot_view_or_change_settlement_details(self):
        operator_role = Role.objects.get(name=Role.RoleName.OPERATOR)
        operator = User.objects.create_user(username='payment-operator', password='test-password')
        operator.is_staff_account = True
        operator.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=operator, role=operator_role)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=operator,
            role=operator_role,
        )
        self.client.force_login(operator)

        response = self.client.get(
            reverse('core:tenant_payout_settings'),
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 403)

    @override_settings(ROOT_URLCONF='config.platform_urls', PLATFORM_ADMIN_HOST='testserver')
    def test_daraja_credentials_are_encrypted_and_not_rendered_by_admin(self):
        configuration = TenantDarajaSettings.objects.create(
            tenant=self.tenant,
            shortcode='123456',
            till_number='654321',
            consumer_key='tenant-consumer-key',
            consumer_secret='tenant-consumer-secret',
            passkey='tenant-passkey',
        )
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT consumer_secret FROM tenants_darajasettings WHERE tenant_id = %s',
                [self.tenant.pk],
            )
            stored_secret = cursor.fetchone()[0]
        self.assertNotEqual(stored_secret, 'tenant-consumer-secret')
        configuration.refresh_from_db()
        self.assertEqual(configuration.consumer_secret, 'tenant-consumer-secret')

        platform_admin = User.objects.create_superuser(
            username='payment-platform-admin',
            password='test-password',
            email='platform-admin@example.test',
        )
        login_as_platform_owner(self.client, platform_admin)
        url = reverse('admin:tenants_tenantdarajasettings_change', args=[configuration.pk])
        response = self.client.get(url, HTTP_HOST='testserver', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'tenant-consumer-secret')
        response = self.client.post(
            url,
            {
                'tenant': str(self.tenant.pk),
                'environment': TenantDarajaSettings.Environment.SANDBOX,
                'account_type': TenantDarajaSettings.AccountType.TILL,
                'shortcode': '123456',
                'till_number': '654321',
                'consumer_key': '',
                'consumer_secret': '',
                'passkey': '',
                '_save': 'Save',
            },
            HTTP_HOST='testserver',
            secure=True,
        )
        self.assertEqual(response.status_code, 302)
        configuration.refresh_from_db()
        self.assertEqual(configuration.consumer_key, 'tenant-consumer-key')
        self.assertEqual(configuration.consumer_secret, 'tenant-consumer-secret')
        self.assertEqual(configuration.passkey, 'tenant-passkey')
