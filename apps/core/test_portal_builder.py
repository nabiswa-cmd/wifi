from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from apps.accounts.models import Role, StaffProfile, User
from apps.core.models import CustomerPortalConfiguration
from apps.core.portal_forms import CustomerPortalConfigurationForm
from apps.tenants.models import Tenant, TenantMembership


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
)
class CustomerPortalBuilderTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Portal ISP',
            slug='portal-isp',
            primary_domain='portal-isp.logicisp.test',
        )
        self.other_tenant = Tenant.objects.create(
            name='Other ISP',
            slug='other-isp',
            primary_domain='other-isp.logicisp.test',
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        self.admin = User.objects.create_user(username='portal-admin', password='test-password')
        self.admin.is_staff_account = True
        self.admin.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=self.admin, role=role)
        TenantMembership.objects.create(tenant=self.tenant, user=self.admin, role=role)
        self.client.force_login(self.admin)

    def test_draft_is_private_until_published_and_publication_is_tenant_scoped(self):
        builder_url = reverse('core:portal_builder')
        response = self.client.post(
            builder_url,
            {
                'draft_welcome_message': 'Draft greeting',
                'draft_payment_instructions': 'Draft payment details',
                'draft_terms': 'Draft terms',
                'draft_support_phone': '',
                'draft_support_email': '',
                'draft_support_info': '',
                'draft_primary_color': '#123abc',
                'draft_layout': CustomerPortalConfiguration.Layout.COMPACT,
                'action': 'save',
            },
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        self.assertEqual(response.status_code, 302)
        configuration = CustomerPortalConfiguration.objects.get(tenant=self.tenant)
        self.assertEqual(configuration.published_snapshot, {})

        response = self.client.get('/', HTTP_HOST=self.tenant.primary_domain, secure=True)
        self.assertNotContains(response, 'Draft greeting')

        response = self.client.post(
            builder_url,
            {
                'draft_welcome_message': 'Published greeting',
                'draft_payment_instructions': 'Pay by mobile money',
                'draft_terms': 'Use responsibly',
                'draft_support_phone': '+254700000000',
                'draft_support_email': 'support@portal-isp.example',
                'draft_support_info': 'Call during business hours.',
                'draft_primary_color': '#123abc',
                'draft_layout': CustomerPortalConfiguration.Layout.COMPACT,
                'action': 'publish',
            },
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        self.assertEqual(response.status_code, 302)
        configuration.refresh_from_db()
        self.assertEqual(configuration.published_snapshot['welcome_message'], 'Published greeting')
        self.assertEqual(configuration.published_snapshot['primary_color'], '#123ABC')
        self.assertEqual(configuration.published_snapshot['support_phone'], '+254700000000')
        self.assertIsNotNone(configuration.published_at)

        response = self.client.get('/', HTTP_HOST=self.tenant.primary_domain, secure=True)
        self.assertContains(response, 'Published greeting')
        self.assertContains(response, 'Pay by mobile money')
        self.assertContains(response, 'Use responsibly')
        self.assertContains(response, 'support@portal-isp.example')
        self.assertContains(response, 'portal-layout-compact')

        response = Client().get('/', HTTP_HOST=self.other_tenant.primary_domain, secure=True)
        self.assertNotContains(response, 'Published greeting')

    def test_portal_logo_rejects_non_raster_content(self):
        configuration = CustomerPortalConfiguration(tenant=self.tenant)
        form = CustomerPortalConfigurationForm(
            data={
                'draft_welcome_message': '',
                'draft_payment_instructions': '',
                'draft_terms': '',
                'draft_support_phone': '',
                'draft_support_email': '',
                'draft_support_info': '',
                'draft_primary_color': '#0B5D58',
                'draft_layout': CustomerPortalConfiguration.Layout.CLASSIC,
            },
            files={
                'draft_logo': SimpleUploadedFile(
                    'logo.svg',
                    b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
                    content_type='image/svg+xml',
                ),
            },
            instance=configuration,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('draft_logo', form.errors)

    def test_portal_logo_accepts_and_reencodes_supported_raster_content(self):
        image_bytes = BytesIO()
        Image.new('RGB', (12, 12), color=(18, 52, 86)).save(image_bytes, format='JPEG')
        form = CustomerPortalConfigurationForm(
            data={
                'draft_welcome_message': '',
                'draft_payment_instructions': '',
                'draft_terms': '',
                'draft_support_phone': '',
                'draft_support_email': '',
                'draft_support_info': '',
                'draft_primary_color': '#0B5D58',
                'draft_layout': CustomerPortalConfiguration.Layout.CLASSIC,
            },
            files={
                'draft_logo': SimpleUploadedFile(
                    'logo.jpg',
                    image_bytes.getvalue(),
                    content_type='image/jpeg',
                ),
            },
            instance=CustomerPortalConfiguration(tenant=self.tenant),
        )
        self.assertTrue(form.is_valid(), form.errors)
        normalized_logo = form.cleaned_data['draft_logo']
        self.assertTrue(normalized_logo.name.endswith('.png'))
        with Image.open(normalized_logo) as encoded:
            self.assertEqual(encoded.format, 'PNG')

    def test_portal_logo_enforces_two_megabyte_limit(self):
        form = CustomerPortalConfigurationForm(
            data={
                'draft_welcome_message': '',
                'draft_payment_instructions': '',
                'draft_terms': '',
                'draft_support_phone': '',
                'draft_support_email': '',
                'draft_support_info': '',
                'draft_primary_color': '#0B5D58',
                'draft_layout': CustomerPortalConfiguration.Layout.CLASSIC,
            },
            files={
                'draft_logo': SimpleUploadedFile(
                    'oversized.png',
                    b'x' * (2 * 1024 * 1024 + 1),
                    content_type='image/png',
                ),
            },
            instance=CustomerPortalConfiguration(tenant=self.tenant),
        )
        self.assertFalse(form.is_valid())
        self.assertIn('draft_logo', form.errors)
