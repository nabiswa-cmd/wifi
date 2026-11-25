from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Role, StaffProfile, User
from apps.mikrotik.models import MikroTikRouter
from apps.tenants.models import Tenant, TenantMembership

from .forms import InternetPackageForm, MikroTikProfileForm


@override_settings(
    ALLOWED_HOSTS=['*'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    SECURE_SSL_REDIRECT=False,
)
class TenantPackageFormTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Package ISP',
            slug='package-isp',
            primary_domain='package-isp.logicisp.test',
        )
        self.other_tenant = Tenant.objects.create(
            name='Other ISP',
            slug='other-package-isp',
            primary_domain='other-package-isp.logicisp.test',
        )
        self.router = MikroTikRouter.objects.create(
            tenant=self.tenant,
            name='Main router',
            is_active=True,
        )
        self.other_router = MikroTikRouter.objects.create(
            tenant=self.other_tenant,
            name='Other router',
            is_active=True,
        )

    def test_profile_registration_only_accepts_a_tenant_owned_router(self):
        form = MikroTikProfileForm(
            data={
                'router': self.router.pk,
                'service_type': 'HOTSPOT',
                'profile_name': 'Customer-5M',
                'rate_limit': '5M/2M',
            },
            tenant=self.tenant,
        )

        self.assertTrue(form.is_valid(), form.errors)
        profile = form.save()
        self.assertEqual(profile.tenant, self.tenant)

        cross_tenant_form = MikroTikProfileForm(
            data={
                'router': self.other_router.pk,
                'service_type': 'HOTSPOT',
                'profile_name': 'Other-profile',
                'rate_limit': '',
            },
            tenant=self.tenant,
        )
        self.assertFalse(cross_tenant_form.is_valid())

    def test_active_package_requires_a_profile_for_the_same_tenant(self):
        package_form = InternetPackageForm(
            data={
                'name': 'Weekly 5M',
                'description': '',
                'price': '350',
                'duration': '7',
                'duration_unit': 'DAYS',
                'download_speed_kbps': '',
                'upload_speed_kbps': '',
                'data_allowance_mb': '',
                'unlimited_data': 'on',
                'fup_limit_mb': '',
                'device_limit': '2',
                'mikrotik_profile': '',
                'is_active': 'on',
                'display_order': '0',
            },
            tenant=self.tenant,
        )

        self.assertFalse(package_form.is_valid())
        self.assertIn('mikrotik_profile', package_form.errors)

    def test_admin_can_save_an_inactive_unmapped_package(self):
        admin_role = Role.objects.get(name=Role.RoleName.SUPER_ADMIN)
        admin = User.objects.create_user(username='package-admin', password='test-password')
        admin.is_staff_account = True
        admin.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=admin, role=admin_role)
        TenantMembership.objects.create(tenant=self.tenant, user=admin, role=admin_role)
        self.client.force_login(admin)

        response = self.client.post(
            reverse('core:packages'),
            {
                'action': 'add_package',
                'name': 'Draft package',
                'description': '',
                'price': '100',
                'duration': '1',
                'duration_unit': 'DAYS',
                'unlimited_data': 'on',
                'device_limit': '1',
                'display_order': '0',
            },
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            self.tenant.packages.filter(name='Draft package', is_active=False).exists(),
        )
