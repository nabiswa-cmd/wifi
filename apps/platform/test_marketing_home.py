from django.test import TestCase, override_settings

from apps.core.models import CustomerPortalConfiguration, SystemSettings
from apps.tenants.models import Tenant


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_ADMIN_HOST='admin.logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
)
class MarketingHomeTests(TestCase):
    def setUp(self):
        self.default_tenant = Tenant.objects.get(slug='logic-isp')
        self.default_tenant.name = 'Private ISP Name'
        self.default_tenant.primary_domain = 'logic-isp.logicisp.test'
        self.default_tenant.save(update_fields=['name', 'primary_domain'])
        SystemSettings.objects.create(
            tenant=self.default_tenant,
            business_name='Private ISP Name',
            phone_number='0712345678',
        )
        CustomerPortalConfiguration.objects.create(
            tenant=self.default_tenant,
            published_snapshot={'welcome_message': 'Tenant-only welcome text'},
        )

    def test_platform_root_displays_marketing_not_default_tenant_customization(self):
        response = self.client.get('/', HTTP_HOST='logicisp.test')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Run your Wi-Fi business from one place')
        self.assertContains(response, 'Get started')
        self.assertContains(response, 'href="/privacy"')
        self.assertContains(response, 'href="/terms"')
        self.assertNotContains(response, 'Private ISP Name')
        self.assertNotContains(response, 'Tenant-only welcome text')

    def test_www_platform_host_uses_marketing_site(self):
        response = self.client.get('/', HTTP_HOST='www.logicisp.test')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Billing and Wi-Fi management for ISPs')

    def test_marketing_page_uses_photos_instead_of_svg_illustrations(self):
        response = self.client.get('/', HTTP_HOST='logicisp.test')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'static/images/LOGIC.jpg')
        self.assertContains(response, 'static/images/router.png')
        self.assertContains(response, 'static/images/packages.png')
        self.assertContains(response, 'Customer portal showing available Wi-Fi packages')
        self.assertContains(response, '--paper: #f5f3f0')
        self.assertContains(response, '--script: "Tangerine"')
        self.assertContains(response, 'h1 { max-width: 680px; margin: 0 0 20px; font-family: var(--script);')
        self.assertContains(response, '@media (prefers-reduced-motion: reduce)')
        self.assertNotContains(response, '<svg')

    def test_tenant_root_keeps_its_own_captive_portal(self):
        response = self.client.get('/', HTTP_HOST=self.default_tenant.primary_domain)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tenant-only welcome text')

    def test_privacy_and_terms_pages_work_on_platform_and_tenant_hosts(self):
        for path, heading in (
            ('/privacy', 'Privacy Policy'),
            ('/terms', 'Terms of Service'),
        ):
            for host in ('logicisp.test', self.default_tenant.primary_domain):
                with self.subTest(path=path, host=host):
                    response = self.client.get(path, HTTP_HOST=host)

                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, heading)
                    self.assertContains(response, 'Draft for review')
