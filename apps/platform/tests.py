from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Role, StaffProfile, User
from apps.billing.models import Payment, Shareholder
from apps.customers.models import Customer
from apps.mikrotik.models import MikroTikRouter
from apps.packages.models import InternetPackage
from apps.tenants.models import Tenant, TenantMembership

from .models import (
    FeatureFlag,
    PlatformAccessGrant,
    PlatformAuditEvent,
    PlatformStaff,
    TenantFeatureOverride,
)
from .permissions import FeatureFlagPermission
from .services import feature_enabled
from .totp import current_totp_step, totp_code


@override_settings(
    ALLOWED_HOSTS=['*'],
    PLATFORM_ADMIN_HOST='admin.logicisp.test',
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_TOTP_ENCRYPTION_KEY='platform-test-key',
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class PlatformAdminTests(TestCase):
    host = {'HTTP_HOST': 'admin.logicisp.test'}

    def setUp(self):
        self.user = User.objects.create_user(
            username='platform-owner',
            email='platform-owner@example.test',
            password='strong-test-password',
            is_staff_account=True,
            is_staff=True,
            is_superuser=True,
        )
        self.secret = 'JBSWY3DPEHPK3PXP'
        self.staff = PlatformStaff.objects.create(
            user=self.user,
            role=PlatformStaff.Role.OWNER,
            totp_secret=self.secret,
            totp_enabled=True,
        )

    def _login_with_mfa(self):
        response = self.client.post(
            '/login/',
            {'username': self.user.username, 'password': 'strong-test-password'},
            **self.host,
        )
        self.assertRedirects(response, '/mfa/verify/', fetch_redirect_response=False)
        code = totp_code(self.secret, current_totp_step())
        response = self.client.post(
            '/mfa/verify/submit/',
            {'code': code},
            **self.host,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith('/tenants/'))
        self.assertEqual(str(self.user.pk), self.client.session['_auth_user_id'])

    def test_platform_host_uses_isolated_urlconf_and_requires_platform_login(self):
        response = self.client.get('/login/', **self.host)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Platform staff sign in')

        tenant_response = self.client.get(
            '/django-admin/',
            HTTP_HOST='logicisp.test',
        )
        self.assertEqual(tenant_response.status_code, 404)

        protected = self.client.get('/tenants/', **self.host)
        self.assertRedirects(protected, '/login/', fetch_redirect_response=False)

    def test_platform_login_requires_totp_and_rejects_replayed_code(self):
        response = self.client.post(
            '/login/',
            {'username': self.user.username, 'password': 'strong-test-password'},
            **self.host,
        )
        self.assertRedirects(response, '/mfa/verify/', fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)

        code = totp_code(self.secret, current_totp_step())
        response = self.client.post('/mfa/verify/submit/', {'code': code}, **self.host)
        self.assertEqual(response.status_code, 302)
        self.assertIn('_auth_user_id', self.client.session)
        self.assertEqual(self.client.get('/django-admin/', **self.host).status_code, 200)

        self.client.post('/logout/', **self.host)
        response = self.client.post(
            '/login/',
            {'username': self.user.username, 'password': 'strong-test-password'},
            **self.host,
        )
        self.assertEqual(response.status_code, 302)
        replay = self.client.post('/mfa/verify/submit/', {'code': code}, **self.host)
        self.assertEqual(replay.status_code, 400)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_first_platform_signin_requires_authenticator_enrollment(self):
        self.staff.totp_secret = ''
        self.staff.totp_enabled = False
        self.staff.totp_last_step = -1
        self.staff.save(update_fields=['totp_secret', 'totp_enabled', 'totp_last_step', 'updated_at'])

        response = self.client.post(
            '/login/',
            {'username': self.user.username, 'password': 'strong-test-password'},
            **self.host,
        )
        self.assertRedirects(response, '/mfa/setup/', fetch_redirect_response=False)
        setup = self.client.get('/mfa/setup/', **self.host)
        self.assertEqual(setup.status_code, 200)
        secret = setup.context['secret']
        code = totp_code(secret, current_totp_step())

        verified = self.client.post(
            '/mfa/setup/verify/',
            {'code': code},
            **self.host,
        )
        self.assertEqual(verified.status_code, 302)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.totp_enabled)
        self.assertEqual(self.staff.totp_secret, secret)
        self.assertIn('_auth_user_id', self.client.session)

    def test_platform_support_access_is_audited_expiring_and_read_only(self):
        tenant = Tenant.objects.create(
            name='Support tenant',
            slug='support-tenant',
            status=Tenant.Status.ACTIVE,
        )
        self._login_with_mfa()

        response = self.client.post(
            f'/tenants/{tenant.pk}/access/start/',
            {'reason': 'Investigating a reported connectivity issue.'},
            **self.host,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(PlatformAccessGrant.objects.filter(
            actor=self.user,
            tenant=tenant,
            ended_at__isnull=True,
        ).exists())
        detail = self.client.get(f'/tenants/{tenant.pk}/', **self.host)
        self.assertContains(detail, 'Read-only support snapshot')
        self.assertContains(detail, 'Only aggregate counts are shown')
        self.assertEqual(
            self.client.post('/features/', **self.host).status_code,
            403,
        )

        stopped = self.client.post('/access/stop/', **self.host)
        self.assertEqual(stopped.status_code, 302)
        self.assertTrue(PlatformAccessGrant.objects.filter(
            actor=self.user,
            tenant=tenant,
            ended_at__isnull=False,
        ).exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(
            action='tenant.access.started',
            target_tenant=tenant,
            actor=self.user,
        ).exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(
            action='tenant.access.ended',
            target_tenant=tenant,
            actor=self.user,
        ).exists())

    def test_inactive_platform_staff_cannot_use_tenant_admin_login(self):
        tenant = Tenant.objects.create(
            name='Only tenant',
            slug='only-tenant',
            status=Tenant.Status.ACTIVE,
        )
        self.staff.is_active = False
        self.staff.save(update_fields=['is_active', 'updated_at'])
        self.client.force_login(self.user)
        response = self.client.get(
            '/admin-portal/login/',
            HTTP_HOST=tenant.primary_domain or 'only-tenant.logicisp.test',
        )
        self.assertEqual(response.status_code, 403)

    def test_platform_owner_can_permanently_delete_tenant_and_preserve_shared_users(self):
        tenant = Tenant.objects.create(
            name='Delete tenant',
            slug='delete-tenant',
            status=Tenant.Status.ACTIVE,
        )
        other_tenant = Tenant.objects.create(
            name='Retained tenant',
            slug='retained-tenant',
            status=Tenant.Status.ACTIVE,
        )
        shared_user = User.objects.create_user(
            username='shared-tenant-user',
            email='shared@example.test',
            password='strong-test-password',
            is_staff_account=True,
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(tenant=tenant, user=shared_user, role=role)
        other_membership = TenantMembership.objects.create(
            tenant=other_tenant,
            user=shared_user,
            role=role,
        )
        customer = Customer.objects.create(
            tenant=tenant,
            user=shared_user,
            full_name='Shared User',
            phone_number='+254700000000',
        )
        package = InternetPackage.objects.create(
            tenant=tenant,
            name='Tenant package',
            price='100.00',
            duration=1,
        )
        payment = Payment.objects.create(
            tenant=tenant,
            customer=customer,
            package=package,
            phone_number=customer.phone_number,
            amount='100.00',
        )
        router = MikroTikRouter.objects.create(tenant=tenant, name='Delete Router')
        PlatformAccessGrant.objects.create(
            actor=self.user,
            tenant=tenant,
            reason='Deletion test grant.',
            expires_at=timezone.now(),
            ended_at=timezone.now(),
        )
        PlatformAuditEvent.objects.create(
            actor=self.user,
            action='tenant.test',
            target_tenant=tenant,
        )
        self._login_with_mfa()

        response = self.client.post(
            f'/tenants/{tenant.pk}/delete/',
            {'confirmation': tenant.slug},
            **self.host,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Tenant.objects.filter(pk=tenant.pk).exists())
        self.assertFalse(Customer.objects.filter(pk=customer.pk).exists())
        self.assertFalse(InternetPackage.objects.filter(pk=package.pk).exists())
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())
        self.assertFalse(MikroTikRouter.objects.filter(pk=router.pk).exists())
        self.assertFalse(TenantMembership.objects.filter(tenant_id=tenant.pk).exists())
        self.assertFalse(PlatformAccessGrant.objects.filter(tenant_id=tenant.pk).exists())
        self.assertTrue(User.objects.filter(pk=shared_user.pk).exists())
        self.assertTrue(TenantMembership.objects.filter(pk=other_membership.pk).exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(
            action='tenant.deleted',
            target_tenant__isnull=True,
            target_id=str(tenant.pk),
            metadata__slug=tenant.slug,
        ).exists())
        self.assertTrue(PlatformAuditEvent.objects.filter(
            action='tenant.test',
            target_tenant__isnull=True,
        ).exists())

    def test_tenant_delete_requires_exact_slug_confirmation(self):
        tenant = Tenant.objects.create(
            name='Confirm tenant',
            slug='confirm-tenant',
            status=Tenant.Status.ACTIVE,
        )
        self._login_with_mfa()

        response = self.client.post(
            f'/tenants/{tenant.pk}/delete/',
            {'confirmation': 'wrong-slug'},
            **self.host,
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(Tenant.objects.filter(pk=tenant.pk).exists())

    def test_only_platform_owner_can_delete_tenant(self):
        tenant = Tenant.objects.create(
            name='Protected tenant',
            slug='protected-tenant',
            status=Tenant.Status.ACTIVE,
        )
        self.staff.role = PlatformStaff.Role.OPERATIONS
        self.staff.save(update_fields=['role', 'updated_at'])
        self._login_with_mfa()

        response = self.client.post(
            f'/tenants/{tenant.pk}/delete/',
            {'confirmation': tenant.slug},
            **self.host,
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Tenant.objects.filter(pk=tenant.pk).exists())


@override_settings(ALLOWED_HOSTS=['*'], PLATFORM_BASE_DOMAIN='logicisp.test')
class FeatureFlagTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Feature tenant',
            slug='feature-tenant',
            primary_domain='feature-tenant.logicisp.test',
            status=Tenant.Status.ACTIVE,
        )
        self.flag = FeatureFlag.objects.get(key='SHAREHOLDERS')

    def test_global_default_and_tenant_override_take_precedence(self):
        self.assertTrue(feature_enabled(self.tenant, 'SHAREHOLDERS'))
        TenantFeatureOverride.objects.create(
            tenant=self.tenant,
            flag=self.flag,
            enabled=False,
        )
        self.assertFalse(feature_enabled(self.tenant, 'SHAREHOLDERS'))
        self.assertFalse(feature_enabled(self.tenant, 'UNKNOWN'))

    def test_disabled_feature_returns_not_found_without_deleting_data(self):
        user = User.objects.create_user(
            username='shareholder-feature-user',
            password='strong-test-password',
            is_staff_account=True,
        )
        shareholder = Shareholder.objects.create(
            user=user,
            tenant=self.tenant,
            full_name='Preserved shareholder',
            contribution=100,
        )
        TenantFeatureOverride.objects.create(
            tenant=self.tenant,
            flag=self.flag,
            enabled=False,
        )

        response = self.client.get(
            '/admin-portal/revenue/',
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Shareholder.objects.filter(pk=shareholder.pk).exists())
        from rest_framework.exceptions import NotFound

        with self.assertRaises(NotFound):
            FeatureFlagPermission().has_permission(
                type('Request', (), {'tenant': self.tenant})(),
                type('View', (), {'required_feature': 'SHAREHOLDERS'})(),
            )

    def test_disabled_feature_hides_shareholder_navigation(self):
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        user = User.objects.create_user(
            username='feature-tenant-admin',
            password='strong-test-password',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=user, role=role)
        TenantMembership.objects.create(tenant=self.tenant, user=user, role=role)
        TenantFeatureOverride.objects.create(
            tenant=self.tenant,
            flag=self.flag,
            enabled=False,
        )
        self.client.force_login(user)

        response = self.client.get('/admin-portal/', HTTP_HOST=self.tenant.primary_domain)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<a href="/admin-portal/revenue/">')
        self.assertNotContains(response, '<a href="/admin-portal/shareholders/activity/">')

    def test_feature_flag_permission_returns_not_found_for_disabled_api_feature(self):
        from rest_framework.exceptions import NotFound

        request = type('Request', (), {'tenant': self.tenant})()
        view = type('View', (), {'required_feature': 'SHAREHOLDERS'})()
        TenantFeatureOverride.objects.create(
            tenant=self.tenant,
            flag=self.flag,
            enabled=False,
        )
        with self.assertRaises(NotFound):
            FeatureFlagPermission().has_permission(request, view)
