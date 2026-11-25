from urllib.parse import urlsplit

from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Role, StaffProfile, User
from apps.core.models import SystemSettings
from apps.tenants.models import Tenant, TenantMembership


@override_settings(
    ALLOWED_HOSTS=['testserver', '.example.test'],
    PLATFORM_BASE_DOMAIN='example.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class TenantAdminSelfServiceTests(TestCase):
    def setUp(self):
        SystemSettings.objects.update_or_create(pk=1, defaults={})
        self.tenant = Tenant.objects.create(
            name='North ISP',
            slug='north-isp',
            primary_domain='north.example.test',
            status=Tenant.Status.ACTIVE,
        )
        self.other_tenant = Tenant.objects.create(
            name='South ISP',
            slug='south-isp',
            primary_domain='south.example.test',
            status=Tenant.Status.ACTIVE,
        )
        self.admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        self.operator_role = Role.objects.get(name=Role.RoleName.OPERATOR)
        self.support_role = Role.objects.get(name=Role.RoleName.SUPPORT)
        self.shareholder_role = Role.objects.get(name=Role.RoleName.SHAREHOLDER)
        self.admin = User.objects.create_user(
            username='north-admin',
            email='admin@north.example.test',
            password='Safe-test-password-2026!',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=self.admin, role=self.admin_role)
        self.admin_membership = TenantMembership.objects.create(
            tenant=self.tenant,
            user=self.admin,
            role=self.admin_role,
        )
        self.client = Client()
        self.client.force_login(self.admin)
        self.host = {'HTTP_HOST': self.tenant.primary_domain}

    def test_tenant_admin_has_team_and_package_controls_but_no_shareholder_role(self):
        team_response = self.client.get(reverse('core:team'), **self.host)
        self.assertEqual(team_response.status_code, 200)
        self.assertContains(team_response, 'Team access')
        self.assertFalse(
            team_response.context['form'].fields['role'].queryset.filter(
                pk=self.shareholder_role.pk,
            ).exists()
        )

        package_response = self.client.get(reverse('core:packages'), **self.host)
        self.assertEqual(package_response.status_code, 200)
        self.assertTrue(package_response.context['can_manage_packages'])

    def test_invite_creates_tenant_membership_and_single_use_password_link(self):
        response = self.client.post(
            reverse('core:team'),
            {
                'email': 'new-staff@north.example.test',
                'first_name': 'New',
                'last_name': 'Staff',
                'role': self.support_role.pk,
            },
            **self.host,
        )
        self.assertRedirects(
            response,
            reverse('core:team'),
            fetch_redirect_response=False,
        )
        self.assertEqual(len(mail.outbox), 1)

        staff_user = User.objects.get(email='new-staff@north.example.test')
        membership = TenantMembership.objects.get(tenant=self.tenant, user=staff_user)
        self.assertEqual(membership.role, self.support_role)
        self.assertTrue(staff_user.is_staff_account)
        self.assertFalse(staff_user.has_usable_password())

        invitation_url = next(
            line for line in mail.outbox[0].body.splitlines() if '/admin-portal/team/set-password/' in line
        )
        invitation_path = urlsplit(invitation_url).path
        set_password_response = self.client.get(
            invitation_path,
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(set_password_response.status_code, 200)

        password_response = self.client.post(
            invitation_path,
            {
                'new_password1': 'Stronger-test-password-2026!',
                'new_password2': 'Stronger-test-password-2026!',
            },
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertRedirects(
            password_response,
            reverse('core:dashboard'),
            fetch_redirect_response=False,
        )
        staff_user.refresh_from_db()
        self.assertTrue(staff_user.check_password('Stronger-test-password-2026!'))

        reused_response = Client().get(
            invitation_path,
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(reused_response.status_code, 400)

    def test_team_actions_are_tenant_scoped_and_inactive_members_cannot_sign_in(self):
        other_admin = User.objects.create_user(
            username='south-admin',
            password='Safe-test-password-2026!',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=other_admin, role=self.admin_role)
        other_membership = TenantMembership.objects.create(
            tenant=self.other_tenant,
            user=other_admin,
            role=self.admin_role,
        )
        foreign_update = self.client.post(
            reverse('core:update_team_member', args=[other_membership.pk]),
            {'role': self.admin_role.pk, 'is_active': 'on'},
            **self.host,
        )
        self.assertEqual(foreign_update.status_code, 404)

        operator = User.objects.create_user(
            username='north-operator',
            password='Safe-test-password-2026!',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=operator, role=self.operator_role)
        operator_membership = TenantMembership.objects.create(
            tenant=self.tenant,
            user=operator,
            role=self.operator_role,
        )
        update_response = self.client.post(
            reverse('core:update_team_member', args=[operator_membership.pk]),
            {'role': self.operator_role.pk},
            **self.host,
        )
        self.assertRedirects(
            update_response,
            reverse('core:team'),
            fetch_redirect_response=False,
        )
        operator_membership.refresh_from_db()
        self.assertFalse(operator_membership.is_active)

        operator_client = Client()
        login_response = operator_client.post(
            reverse('core:admin_login'),
            {'username': operator.username, 'password': 'Safe-test-password-2026!'},
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(login_response.status_code, 403)
        self.assertContains(login_response, 'access to this business has been disabled', status_code=403)

    def test_shareholders_cannot_manage_team_or_assign_themselves_more_access(self):
        shareholder = User.objects.create_user(
            username='north-shareholder',
            password='Safe-test-password-2026!',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=shareholder, role=self.shareholder_role)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=shareholder,
            role=self.shareholder_role,
        )
        shareholder_client = Client()
        shareholder_client.force_login(shareholder)

        response = shareholder_client.get(reverse('core:team'), **self.host)
        self.assertEqual(response.status_code, 403)

        self.assertEqual(
            shareholder_client.post(
                reverse('core:team'),
                {
                    'email': 'intruder@north.example.test',
                    'role': self.admin_role.pk,
                },
                **self.host,
            ).status_code,
            403,
        )

