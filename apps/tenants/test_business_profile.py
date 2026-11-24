from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Role, StaffProfile, User
from apps.billing.models import Shareholder

from .context import tenant_context
from .models import Tenant, TenantMembership


@override_settings(
    ALLOWED_HOSTS=['*'],
    DEFAULT_FROM_EMAIL='noreply@logicisp.test',
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    PLATFORM_BASE_DOMAIN='logicisp.test',
)
class TenantBusinessProfileTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='My ISP',
            slug='my-isp',
            primary_domain='my-isp.logicisp.test',
        )
        self.admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        self.admin = User.objects.create_user(
            username='tenant-admin',
            email='admin@example.test',
            password='strong-test-password',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=self.admin, role=self.admin_role)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=self.admin,
            role=self.admin_role,
        )
        self.shareholder_user = User.objects.create_user(
            username='tenant-shareholder',
            email='shareholder@example.test',
            password='strong-test-password',
        )
        with tenant_context(self.tenant):
            Shareholder.objects.create(
                tenant=self.tenant,
                user=self.shareholder_user,
                full_name='Tenant Shareholder',
            )
        self.client.force_login(self.admin)
        self.host = {'HTTP_HOST': self.tenant.primary_domain, 'secure': True}

    def test_profile_saves_business_and_portal_address_and_emails_admin_and_shareholder(self):
        response = self.client.post(
            reverse('tenants:business_profile'),
            {'business_name': 'Acme Wireless', 'subdomain': 'acme-wireless'},
            **self.host,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            'https://acme-wireless.logicisp.test/admin-portal/business-profile/',
        )
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.name, 'Acme Wireless')
        self.assertEqual(self.tenant.slug, 'acme-wireless')
        self.assertEqual(self.tenant.primary_domain, 'acme-wireless.logicisp.test')
        self.assertEqual(len(mail.outbox), 2)
        self.assertCountEqual(
            [message.to[0] for message in mail.outbox],
            ['admin@example.test', 'shareholder@example.test'],
        )
        for message in mail.outbox:
            self.assertIn('https://acme-wireless.logicisp.test/', message.body)

    def test_reserved_and_taken_portal_addresses_are_rejected_without_saving(self):
        Tenant.objects.create(
            name='Another ISP',
            slug='another-isp',
            primary_domain='another-isp.logicisp.test',
        )

        for subdomain in ('admin', 'another-isp'):
            response = self.client.post(
                reverse('tenants:business_profile'),
                {'business_name': 'Changed Name', 'subdomain': subdomain},
                **self.host,
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn('subdomain', response.context['form'].errors)

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.name, 'My ISP')
        self.assertEqual(self.tenant.slug, 'my-isp')
        self.assertEqual(mail.outbox, [])

    def test_footer_is_only_rendered_on_the_customer_portal_landing_page(self):
        customer_response = self.client.get('/', HTTP_HOST=self.tenant.primary_domain)
        self.assertEqual(customer_response.status_code, 200)
        self.assertContains(customer_response, 'class="site-footer"')

        admin_response = self.client.get(
            reverse('tenants:business_profile'),
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(admin_response.status_code, 200)
        self.assertNotContains(admin_response, 'class="site-footer"')
