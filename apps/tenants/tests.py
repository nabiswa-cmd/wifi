import re
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.core.exceptions import ValidationError
from django.core import mail
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, StaffProfile, User
from apps.billing.models import EarningsPeriod, Payment, TenantSubscription
from apps.core.finance import wallet_summary
from apps.customers.models import Customer
from apps.loyalty.models import LoyaltyConfig, PointsLedger
from apps.mikrotik.models import InternetSession, MikroTikJob, MikroTikRouter
from apps.packages.models import InternetPackage, PackageProfile
from apps.platform.test_utils import login_as_platform_owner
from apps.vouchers.models import Voucher, VoucherBatch

from .context import tenant_context
from .middleware import TenantResolutionMiddleware
from .models import Tenant, TenantMembership, TenantSignupVerification
from .roles import staff_role_name
from .views import _trusted_google_picture_url


@override_settings(ALLOWED_HOSTS=['*'])
class TenantMembershipTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Example ISP', slug='example-isp')
        self.user = User.objects.create_user(username='owner', password='test-password')
        self.role = Role.objects.get(name=Role.RoleName.ADMIN)

    def test_user_can_be_member_of_different_tenants(self):
        another_tenant = Tenant.objects.create(name='Another ISP', slug='another-isp')

        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=self.role)
        TenantMembership.objects.create(tenant=another_tenant, user=self.user, role=self.role)

        self.assertEqual(self.user.tenant_memberships.count(), 2)

    def test_duplicate_membership_in_same_tenant_is_rejected(self):
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=self.role)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=self.role)

    def test_staff_role_is_resolved_from_the_current_tenant_membership(self):
        another_tenant = Tenant.objects.create(name='Another ISP', slug='another-isp')
        super_admin = Role.objects.get(name=Role.RoleName.SUPER_ADMIN)
        operator = Role.objects.get(name=Role.RoleName.OPERATOR)
        self.user.is_staff_account = True
        self.user.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=self.user, role=super_admin)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=super_admin)
        TenantMembership.objects.create(tenant=another_tenant, user=self.user, role=operator)

        with tenant_context(self.tenant):
            self.assertEqual(staff_role_name(self.user), Role.RoleName.SUPER_ADMIN)
        with tenant_context(another_tenant):
            self.assertEqual(staff_role_name(self.user), Role.RoleName.OPERATOR)

    def test_inactive_membership_does_not_fall_back_to_global_staff_role(self):
        self.user.is_staff_account = True
        self.user.save(update_fields=['is_staff_account'])
        StaffProfile.objects.create(user=self.user, role=self.role)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=self.user,
            role=self.role,
            is_active=False,
        )

        with tenant_context(self.tenant):
            self.assertIsNone(staff_role_name(self.user))

    def test_scoped_manager_filters_reads_and_assigns_new_records(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            first = InternetPackage.objects.create(name='First', price=10, duration=1)
        with tenant_context(other_tenant):
            second = InternetPackage.objects.create(name='Second', price=20, duration=1)
            self.assertEqual(list(InternetPackage.objects.values_list('name', flat=True)), ['Second'])
            self.assertEqual(second.tenant, other_tenant)
        self.assertNotEqual(first.tenant, second.tenant)

    def test_saves_and_bulk_updates_cannot_move_records_between_tenants(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            customer = Customer.objects.create(full_name='First', phone_number='254700000001')
        with tenant_context(other_tenant):
            package = InternetPackage.objects.create(name='Other package', price=10, duration=1)
            with self.assertRaises(ValidationError):
                Payment.objects.create(
                    customer=customer,
                    package=package,
                    phone_number=customer.phone_number,
                    amount=10,
                )
            customer.tenant = self.tenant
            with self.assertRaises(ValidationError):
                customer.save()
            customer.tenant = self.tenant
            with self.assertRaises(ValueError):
                Customer.objects.bulk_update([customer], ['tenant'])
        customer.refresh_from_db()
        self.assertEqual(customer.tenant, self.tenant)

    def test_customer_phone_numbers_are_unique_per_tenant(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            first = Customer.objects.create(full_name='First', phone_number='254700000001')
        with tenant_context(other_tenant):
            second = Customer.objects.create(full_name='Second', phone_number='254700000001')
            self.assertEqual(Customer.objects.get(phone_number='254700000001').pk, second.pk)
        self.assertNotEqual(first.pk, second.pk)

    def test_voucher_batches_and_vouchers_are_scoped_to_their_tenant(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            package = InternetPackage.objects.create(name='First package', price=10, duration=1)
            batch = VoucherBatch.objects.create(name='First batch', package=package, quantity=1)
            vouchers = batch.generate_vouchers()
            self.assertEqual(VoucherBatch.objects.count(), 1)
            self.assertEqual(len(vouchers), 1)
        with tenant_context(other_tenant):
            self.assertEqual(VoucherBatch.objects.count(), 0)
            self.assertEqual(vouchers[0].tenant, self.tenant)
            self.assertEqual(Voucher.objects.count(), 0)

    def test_loyalty_settings_and_ledger_are_scoped_to_their_tenant(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            first_config = LoyaltyConfig.load()
            first_config.enabled = True
            first_config.save()
            first_customer = Customer.objects.create(full_name='First', phone_number='254700000001')
        with tenant_context(other_tenant):
            second_config = LoyaltyConfig.load()
            second_customer = Customer.objects.create(full_name='Second', phone_number='254700000001')
            PointsLedger.objects.create(
                customer=second_customer,
                kind=PointsLedger.Kind.ADJUST,
                points=10,
            )
            self.assertNotEqual(first_config.pk, second_config.pk)
            self.assertFalse(second_config.enabled)
            self.assertEqual(PointsLedger.objects.count(), 1)
        with tenant_context(self.tenant):
            self.assertTrue(LoyaltyConfig.load().enabled)
            self.assertEqual(PointsLedger.objects.count(), 0)
            self.assertEqual(first_customer.tenant, self.tenant)

    def test_finance_periods_and_revenue_are_isolated_per_tenant(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        periods = {}
        for tenant, name, amount, phone in [
            (self.tenant, 'First package', 100, '254700000001'),
            (other_tenant, 'Second package', 250, '254700000002'),
        ]:
            with tenant_context(tenant):
                package = InternetPackage.objects.create(name=name, price=amount, duration=1)
                customer = Customer.objects.create(full_name=name, phone_number=phone)
                periods[tenant.pk] = EarningsPeriod.current().pk
                Payment.objects.create(
                    customer=customer,
                    package=package,
                    phone_number=phone,
                    amount=amount,
                    status=Payment.Status.SUCCESS,
                )

        with tenant_context(self.tenant):
            self.assertEqual(EarningsPeriod.current().pk, periods[self.tenant.pk])
            self.assertEqual(EarningsPeriod.current().compute_revenue(), 100)
            self.assertEqual(wallet_summary()['revenue'], 100)
        with tenant_context(other_tenant):
            self.assertEqual(EarningsPeriod.current().pk, periods[other_tenant.pk])
            self.assertEqual(EarningsPeriod.current().compute_revenue(), 250)
            self.assertEqual(wallet_summary()['revenue'], 250)

    def test_router_jobs_sessions_and_package_profiles_are_tenant_scoped(self):
        other_tenant = Tenant.objects.create(name='Other ISP', slug='other-isp')
        with tenant_context(self.tenant):
            profile = PackageProfile.objects.create(
                name='Standard',
                download_speed_kbps=5000,
                upload_speed_kbps=1000,
            )
            router = MikroTikRouter.objects.create(
                name='First router', host='192.0.2.1', username='agent', password='secret',
            )
            customer = Customer.objects.create(full_name='First', phone_number='254700000001')
            job = MikroTikJob.objects.create(
                router=router,
                job_type=MikroTikJob.JobType.CREATE_USER,
                payload={'username': 'first'},
            )
            session = InternetSession.objects.create(customer=customer, router=router)

        with tenant_context(other_tenant):
            other_profile = PackageProfile.objects.create(
                name='Standard',
                download_speed_kbps=5000,
                upload_speed_kbps=1000,
            )
            self.assertNotEqual(profile.pk, other_profile.pk)
            self.assertEqual(MikroTikJob.objects.count(), 0)
            self.assertEqual(InternetSession.objects.count(), 0)
        self.assertEqual(job.tenant, self.tenant)
        self.assertEqual(session.tenant, self.tenant)

    def test_unknown_host_fails_closed_when_multiple_tenants_exist(self):
        self.tenant.primary_domain = 'first.example'
        self.tenant.save(update_fields=['primary_domain'])
        Tenant.objects.create(name='Second ISP', slug='second-isp', primary_domain='second.example')
        request = RequestFactory().get('/', HTTP_HOST='unknown.example')

        response = TenantResolutionMiddleware(lambda req: HttpResponse('ok'))(request)

        self.assertEqual(response.status_code, 404)

    def test_staff_without_membership_cannot_enter_another_tenant(self):
        self.tenant.primary_domain = 'first.example'
        self.tenant.save(update_fields=['primary_domain'])
        Tenant.objects.create(name='Second ISP', slug='second-isp', primary_domain='second.example')
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=self.role)
        request = RequestFactory().get('/', HTTP_HOST='second.example')
        self.user.is_staff_account = True
        request.user = self.user

        response = TenantResolutionMiddleware(lambda req: HttpResponse('ok'))(request)

        self.assertEqual(response.status_code, 403)
        signup_request = RequestFactory().get('/signup/', HTTP_HOST='second.example')
        signup_request.user = self.user
        signup_response = TenantResolutionMiddleware(
            lambda req: HttpResponse(req.tenant.slug)
        )(signup_request)
        self.assertEqual(signup_response.status_code, 200)

    def test_customer_cannot_enter_a_different_tenants_portal(self):
        Customer.objects.create(full_name='Customer', phone_number='254700000001', user=self.user)
        Tenant.objects.create(name='Second ISP', slug='second-isp', primary_domain='second.example')
        request = RequestFactory().get('/', HTTP_HOST='second.example')
        request.user = self.user

        response = TenantResolutionMiddleware(lambda req: HttpResponse('ok'))(request)

        self.assertEqual(response.status_code, 403)

    @override_settings(
        PLATFORM_BASE_DOMAIN='logicisp.test',
        PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
        ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    )
    def test_base_domain_and_tenant_subdomains_resolve(self):
        default_tenant = Tenant.objects.get(slug='logic-isp')
        root_request = RequestFactory().get('/', HTTP_HOST='logicisp.test')
        root_response = TenantResolutionMiddleware(
            lambda req: HttpResponse(req.tenant.slug)
        )(root_request)
        self.assertEqual(root_response.content.decode(), default_tenant.slug)

        tenant_request = RequestFactory().get('/', HTTP_HOST=f'{self.tenant.slug}.logicisp.test')
        tenant_response = TenantResolutionMiddleware(
            lambda req: HttpResponse(req.tenant.slug)
        )(tenant_request)
        self.assertEqual(tenant_response.content.decode(), self.tenant.slug)

        unknown_request = RequestFactory().get('/', HTTP_HOST='unknown.logicisp.test')
        unknown_response = TenantResolutionMiddleware(lambda req: HttpResponse('ok'))(unknown_request)
        self.assertEqual(unknown_response.status_code, 404)

    @override_settings(
        PLATFORM_BASE_DOMAIN='logicisp.test',
        PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
        ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
        ROOT_URLCONF='config.platform_urls',
        PLATFORM_ADMIN_HOST='testserver',
    )
    def test_platform_admin_can_create_tenant_and_initial_admin(self):
        admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        owner = User.objects.create_user(username='new-tenant-owner', password='test-password')
        platform_admin = User.objects.create_superuser(
            username='platform-admin', password='test-password', email='platform@example.test',
        )
        client = Client()
        login_as_platform_owner(client, platform_admin)

        response = client.post(
            reverse('admin:tenants_tenant_add'),
            {
                'name': 'New ISP',
                'slug': 'new-isp',
                'primary_domain': '',
                'country': 'KE',
                'currency': 'KES',
                'timezone': 'Africa/Nairobi',
                'status': Tenant.Status.TRIAL,
                'platform_commission_percent': '5.00',
                'trial_ends_at_0': '',
                'trial_ends_at_1': '',
                'memberships-TOTAL_FORMS': '1',
                'memberships-INITIAL_FORMS': '0',
                'memberships-MIN_NUM_FORMS': '1',
                'memberships-MAX_NUM_FORMS': '1000',
                'memberships-0-id': '',
                'memberships-0-user': str(owner.pk),
                'memberships-0-role': str(admin_role.pk),
                'memberships-0-is_active': 'on',
            },
            HTTP_HOST='testserver',
            secure=True,
        )

        self.assertEqual(response.status_code, 302, response.content.decode()[:2000])
        tenant = Tenant.objects.get(slug='new-isp')
        self.assertEqual(tenant.primary_domain, 'new-isp.logicisp.test')
        membership = TenantMembership.objects.get(tenant=tenant, user=owner)
        self.assertEqual(membership.role, admin_role)
        self.assertTrue(membership.role.has_permission('manage_customers'))
        self.assertTrue(membership.role.has_permission('manage_packages'))
        change_url = reverse('admin:tenants_tenantmembership_change', args=[membership.pk])
        response = client.post(change_url, {}, HTTP_HOST='testserver', secure=True)
        self.assertEqual(response.status_code, 403)
        delete_url = reverse('admin:tenants_tenantmembership_delete', args=[membership.pk])
        response = client.get(delete_url, HTTP_HOST='testserver', secure=True)
        self.assertEqual(response.status_code, 403)
        owner.refresh_from_db()
        self.assertTrue(owner.is_staff_account)
        self.assertTrue(owner.staff_profile.is_active_staff)

        routed_request = RequestFactory().get('/', HTTP_HOST=tenant.primary_domain)
        routed_response = TenantResolutionMiddleware(
            lambda req: HttpResponse(staff_role_name(owner, req.tenant))
        )(routed_request)
        self.assertEqual(routed_response.content.decode(), Role.RoleName.ADMIN)


@override_settings(
    ALLOWED_HOSTS=['*'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SESSION_COOKIE_DOMAIN='.logicisp.test',
    CSRF_COOKIE_DOMAIN='.logicisp.test',
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='no-reply@logicisp.test',
    GOOGLE_OAUTH_CLIENT_ID='test-google-client-id',
    GOOGLE_OAUTH_CLIENT_SECRET='test-google-client-secret',
)
class TenantSignupTests(TestCase):
    host = {'HTTP_HOST': 'logicisp.test', 'secure': True}

    def test_only_https_google_profile_images_are_saved(self):
        self.assertEqual(
            _trusted_google_picture_url('https://lh3.googleusercontent.com/a/profile-photo'),
            'https://lh3.googleusercontent.com/a/profile-photo',
        )
        self.assertEqual(
            _trusted_google_picture_url('https://attacker.example/pixel'),
            '',
        )
        self.assertEqual(
            _trusted_google_picture_url('http://lh3.googleusercontent.com/a/profile-photo'),
            '',
        )

    def test_signup_and_login_pages_offer_the_expected_auth_options(self):
        response = self.client.get(reverse('tenants:signup'), **self.host)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create account')
        self.assertContains(response, 'Continue with Google')
        self.assertContains(response, 'one-day free trial')
        self.assertNotContains(response, 'g_id_onload')
        self.assertNotContains(response, 'handleGoogleOneTapSignup')

        response = self.client.get(reverse('core:admin_login'), **self.host)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Email or username')
        self.assertContains(response, 'Continue with Google')
        self.assertContains(response, 'Create an account')
        self.assertContains(response, 'login-layout')
        self.assertNotContains(response, 'g_id_onload')
        self.assertNotContains(response, 'handleGoogleOneTapLogin')
        self.assertEqual(response.content.decode().count('Continue with Google'), 1)

    def test_google_signup_allows_omitting_business_name(self):
        response = self.client.post(
            reverse('tenants:signup_google'),
            {'business_name': ''},
            **self.host,
        )
        self.assertEqual(response.status_code, 302)
        state = parse_qs(urlsplit(response['Location']).query)['state'][0]
        token_response = Mock()
        token_response.json.return_value = {'access_token': 'google-test-access-token'}
        profile_response = Mock()
        profile_response.json.return_value = {
            'email': 'unnamed-google-owner@example.test',
            'email_verified': True,
            'name': 'Unnamed Google Owner',
        }
        with (
            patch('apps.tenants.views.requests.post', return_value=token_response),
            patch('apps.tenants.views.requests.get', return_value=profile_response),
        ):
            response = self.client.get(
                f'{reverse("tenants:google_callback")}?' +
                urlencode({'state': state, 'code': 'test-code'}),
                **self.host,
            )

        tenant = Tenant.objects.get(name='My ISP')
        owner = User.objects.get(email='unnamed-google-owner@example.test')
        self.assertEqual(response['Location'], f'https://{tenant.primary_domain}/admin-portal/')
        self.assertTrue(TenantMembership.objects.filter(tenant=tenant, user=owner).exists())

    def _email_signup(self, email='owner@example.test', business_name='New Example ISP'):
        form_data = {
            'owner_name': 'Example Owner',
            'email': email,
            'password': 'Strong-test-password-9!',
            'password_confirmation': 'Strong-test-password-9!',
            'action': 'email',
        }
        if business_name is not None:
            form_data['business_name'] = business_name
        response = self.client.post(
            reverse('tenants:signup'),
            form_data,
            **self.host,
        )
        return response

    def _latest_otp(self):
        body = mail.outbox[-1].body
        match = re.search(r'(?m)^(\d{6})$', body)
        self.assertIsNotNone(match)
        return match.group(1)

    def test_email_signup_requires_otp_before_creating_tenant_and_welcomes_owner(self):
        response = self._email_signup()

        self.assertRedirects(response, reverse('tenants:signup_verify'), fetch_redirect_response=False)
        self.assertFalse(Tenant.objects.filter(slug='new-example-isp').exists())
        self.assertFalse(User.objects.filter(email='owner@example.test').exists())
        pending = TenantSignupVerification.objects.get(email='owner@example.test')
        self.assertNotEqual(pending.password_hash, 'Strong-test-password-9!')
        self.assertNotEqual(pending.otp_hash, self._latest_otp())
        self.assertEqual(mail.outbox[0].subject, 'Verify your email for LOGIC ISP')

        response = self.client.post(
            reverse('tenants:signup_verify'),
            {'action': 'verify', 'code': self._latest_otp()},
            **self.host,
        )

        self.assertEqual(
            response['Location'],
            'https://new-example-isp.logicisp.test/admin-portal/',
        )
        tenant = Tenant.objects.get(slug='new-example-isp')
        owner = User.objects.get(email='owner@example.test')
        self.assertEqual(tenant.primary_domain, 'new-example-isp.logicisp.test')
        self.assertEqual(tenant.status, Tenant.Status.TRIAL)
        subscription = TenantSubscription.objects.get(tenant=tenant)
        self.assertEqual(subscription.status, TenantSubscription.Status.TRIAL)
        self.assertEqual(subscription.current_period_end, tenant.trial_ends_at)
        self.assertEqual(
            subscription.current_period_end - subscription.current_period_start,
            timedelta(days=1),
        )
        self.assertTrue(owner.is_staff_account)
        self.assertTrue(owner.check_password('Strong-test-password-9!'))
        self.assertEqual(
            TenantMembership.objects.get(tenant=tenant, user=owner).role.name,
            Role.RoleName.ADMIN,
        )
        self.assertFalse(TenantSignupVerification.objects.filter(email=owner.email).exists())
        self.assertIn('Welcome to LOGIC ISP', mail.outbox[1].subject)
        self.assertIn('new-example-isp.logicisp.test/admin-portal/', mail.outbox[1].body)
        self.assertEqual(response.cookies['sessionid']['domain'], '.logicisp.test')

    def test_business_name_can_be_omitted_at_signup(self):
        response = self._email_signup(
            email='unnamed-owner@example.test',
            business_name='',
        )
        self.assertRedirects(
            response,
            reverse('tenants:signup_verify'),
            fetch_redirect_response=False,
        )

        response = self.client.post(
            reverse('tenants:signup_verify'),
            {'action': 'verify', 'code': self._latest_otp()},
            **self.host,
        )

        tenant = Tenant.objects.get(primary_domain__startswith='isp-')
        self.assertEqual(tenant.name, 'My ISP')
        self.assertTrue(tenant.slug.startswith('isp-'))
        self.assertEqual(response.status_code, 302)

    def test_owner_can_sign_in_with_verified_email_on_their_tenant_host(self):
        self._email_signup()
        self.client.post(
            reverse('tenants:signup_verify'),
            {'action': 'verify', 'code': self._latest_otp()},
            **self.host,
        )
        tenant = Tenant.objects.get(slug='new-example-isp')
        self.client.logout()

        response = self.client.post(
            reverse('core:admin_login'),
            {'username': 'owner@example.test', 'password': 'Strong-test-password-9!'},
            HTTP_HOST=tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('core:dashboard'))

    def test_owner_cannot_sign_in_on_another_tenants_host(self):
        tenant = Tenant.objects.create(
            name='Private ISP',
            slug='private-isp',
            primary_domain='private-isp.logicisp.test',
        )
        user = User.objects.create_user(
            username='private-owner',
            email='private-owner@example.test',
            password='Strong-test-password-9!',
            is_staff_account=True,
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(tenant=tenant, user=user, role=role)

        response = self.client.post(
            reverse('core:admin_login'),
            {'username': 'private-owner@example.test', 'password': 'Strong-test-password-9!'},
            **self.host,
        )

        self.assertEqual(response.status_code, 403)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_invalid_otp_is_limited_and_does_not_create_tenant(self):
        self._email_signup()
        code = self._latest_otp()
        wrong_code = '999999' if code != '999999' else '999998'

        for attempt in range(5):
            response = self.client.post(
                reverse('tenants:signup_verify'),
                {'action': 'verify', 'code': wrong_code},
                **self.host,
            )

        self.assertContains(response, 'Too many incorrect codes', status_code=200)
        self.assertFalse(TenantSignupVerification.objects.filter(email='owner@example.test').exists())
        self.assertFalse(Tenant.objects.filter(slug='new-example-isp').exists())

    def test_google_signup_provisions_tenant_only_for_verified_email(self):
        response = self.client.post(
            reverse('tenants:signup_google'),
            {'business_name': 'Google Example ISP'},
            **self.host,
        )
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response['Location']).query)
        state = query['state'][0]
        self.assertEqual(query['redirect_uri'][0], 'https://logicisp.test/signup/google/callback/')
        self.assertEqual(query['code_challenge_method'][0], 'S256')

        token_response = Mock()
        token_response.json.return_value = {'access_token': 'google-test-access-token'}
        profile_response = Mock()
        profile_response.json.return_value = {
            'email': 'google-owner@example.test',
            'email_verified': True,
            'name': 'Google Owner',
            'picture': 'https://lh3.googleusercontent.com/a/google-owner-photo',
        }
        with (
            patch('apps.tenants.views.requests.post', return_value=token_response),
            patch('apps.tenants.views.requests.get', return_value=profile_response),
        ):
            response = self.client.get(
                f'{reverse("tenants:google_callback")}?{urlencode({"state": state, "code": "test-code"})}',
                **self.host,
            )

        self.assertEqual(
            response['Location'],
            'https://google-example-isp.logicisp.test/admin-portal/',
        )
        tenant = Tenant.objects.get(slug='google-example-isp')
        owner = User.objects.get(email='google-owner@example.test')
        self.assertFalse(owner.has_usable_password())
        self.assertEqual(
            TenantMembership.objects.get(tenant=tenant, user=owner).role.name,
            Role.RoleName.ADMIN,
        )
        self.assertEqual(
            owner.google_picture_url,
            'https://lh3.googleusercontent.com/a/google-owner-photo',
        )
        self.assertIn('Welcome to LOGIC ISP', mail.outbox[0].subject)
        dashboard = self.client.get(
            reverse('core:dashboard'),
            HTTP_HOST=tenant.primary_domain,
            secure=True,
        )
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, 'admin-profile-avatar')
        self.assertContains(dashboard, owner.google_picture_url)

    def test_google_signup_rejects_unverified_email(self):
        response = self.client.post(
            reverse('tenants:signup_google'),
            {'business_name': 'Google Example ISP'},
            **self.host,
        )
        state = parse_qs(urlsplit(response['Location']).query)['state'][0]
        token_response = Mock()
        token_response.json.return_value = {'access_token': 'google-test-access-token'}
        profile_response = Mock()
        profile_response.json.return_value = {
            'email': 'unverified@example.test',
            'email_verified': False,
            'name': 'Unverified Owner',
        }
        with (
            patch('apps.tenants.views.requests.post', return_value=token_response),
            patch('apps.tenants.views.requests.get', return_value=profile_response),
        ):
            response = self.client.get(
                f'{reverse("tenants:google_callback")}?{urlencode({"state": state, "code": "test-code"})}',
                **self.host,
            )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Tenant.objects.filter(slug='google-example-isp').exists())
        self.assertFalse(User.objects.filter(email='unverified@example.test').exists())

    def test_google_one_tap_signup_provisions_tenant_from_verified_credential(self):
        token_response = Mock()
        token_response.json.return_value = {
            'aud': 'test-google-client-id',
            'iss': 'https://accounts.google.com',
            'exp': str(int(timezone.now().timestamp()) + 600),
            'email': 'one-tap-owner@example.test',
            'email_verified': 'true',
            'name': 'One Tap Owner',
            'picture': 'https://lh3.googleusercontent.com/a/one-tap-owner-photo',
        }
        with patch(
            'apps.tenants.views.requests.get',
            return_value=token_response,
        ):
            response = self.client.post(
                reverse('tenants:google_one_tap'),
                {
                    'flow': 'signup',
                    'credential': 'test-one-tap-credential',
                    'business_name': 'One Tap ISP',
                },
                **self.host,
            )

        self.assertEqual(
            response['Location'],
            'https://one-tap-isp.logicisp.test/admin-portal/',
        )
        tenant = Tenant.objects.get(slug='one-tap-isp')
        owner = User.objects.get(email='one-tap-owner@example.test')
        self.assertEqual(tenant.status, Tenant.Status.TRIAL)
        self.assertEqual(
            TenantSubscription.objects.get(tenant=tenant).status,
            TenantSubscription.Status.TRIAL,
        )
        self.assertIsNotNone(tenant.trial_ends_at)
        self.assertTrue(owner.is_staff_account)
        self.assertFalse(owner.has_usable_password())
        self.assertEqual(
            TenantMembership.objects.get(tenant=tenant, user=owner).role.name,
            Role.RoleName.ADMIN,
        )
        self.assertEqual(
            owner.google_picture_url,
            'https://lh3.googleusercontent.com/a/one-tap-owner-photo',
        )

    def test_google_login_without_credential_shows_redirect_flow_guidance(self):
        response = self.client.post(
            reverse('tenants:google_one_tap'),
            {'flow': 'login', 'credential': ''},
            **self.host,
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'use the Continue with Google button', status_code=400)
        self.assertNotContains(
            response,
            'Google One Tap did not provide a credential',
            status_code=400,
        )

    def test_google_one_tap_login_requires_tenant_membership(self):
        tenant = Tenant.objects.create(
            name='One Tap Tenant',
            slug='one-tap-tenant',
            primary_domain='one-tap-tenant.logicisp.test',
        )
        owner = User.objects.create_user(
            username='one-tap-login-owner',
            email='one-tap-login@example.test',
            password=None,
            is_staff_account=True,
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(tenant=tenant, user=owner, role=role)

        token_response = Mock()
        token_response.json.return_value = {
            'aud': 'test-google-client-id',
            'iss': 'accounts.google.com',
            'exp': str(int(timezone.now().timestamp()) + 600),
            'email': 'one-tap-login@example.test',
            'email_verified': True,
            'name': 'One Tap Login',
            'picture': 'https://lh3.googleusercontent.com/a/one-tap-login-photo',
        }
        with patch(
            'apps.tenants.views.requests.get',
            return_value=token_response,
        ):
            response = self.client.post(
                reverse('tenants:google_one_tap'),
                {
                    'flow': 'login',
                    'credential': 'test-one-tap-credential',
                },
                HTTP_HOST=tenant.primary_domain,
                secure=True,
            )

        self.assertEqual(
            response['Location'],
            'https://one-tap-tenant.logicisp.test/admin-portal/',
        )
        self.assertEqual(self.client.session['_auth_user_id'], str(owner.pk))
        owner.refresh_from_db()
        self.assertEqual(
            owner.google_picture_url,
            'https://lh3.googleusercontent.com/a/one-tap-login-photo',
        )

    def test_google_login_authenticates_only_for_the_tenant_membership(self):
        tenant = Tenant.objects.create(
            name='Google Login ISP',
            slug='google-login-isp',
            primary_domain='google-login-isp.logicisp.test',
        )
        user = User.objects.create_user(
            username='google-login-owner',
            email='google-login@example.test',
            password=None,
            is_staff_account=True,
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(tenant=tenant, user=user, role=role)
        StaffProfile.objects.create(user=user, role=role)

        response = self.client.get(
            reverse('tenants:google_login'),
            HTTP_HOST=tenant.primary_domain,
            secure=True,
        )
        state = parse_qs(urlsplit(response['Location']).query)['state'][0]
        token_response = Mock()
        token_response.json.return_value = {'access_token': 'google-test-access-token'}
        profile_response = Mock()
        profile_response.json.return_value = {
            'email': 'google-login@example.test',
            'email_verified': True,
            'name': 'Google Login Owner',
        }
        with (
            patch('apps.tenants.views.requests.post', return_value=token_response),
            patch('apps.tenants.views.requests.get', return_value=profile_response),
        ):
            response = self.client.get(
                f'{reverse("tenants:google_callback")}?{urlencode({"state": state, "code": "test-code"})}',
                **self.host,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            'https://google-login-isp.logicisp.test/admin-portal/',
        )
        self.assertEqual(self.client.session['_auth_user_id'], str(user.pk))

    def test_google_login_on_platform_root_resolves_the_default_tenant(self):
        tenant = Tenant.objects.get(slug='logic-isp')
        user = User.objects.create_user(
            username='default-google-owner',
            email='default-google@example.test',
            password=None,
            is_staff_account=True,
        )
        role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(tenant=tenant, user=user, role=role)

        response = self.client.get(reverse('tenants:google_login'), **self.host)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.client.session['tenant_google_auth']['tenant_slug'],
            tenant.slug,
        )

    def test_tenant_signup_rejects_console_email_backend_in_production(self):
        with override_settings(
            DEBUG=False,
            EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend',
        ):
            response = self._email_signup()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(TenantSignupVerification.objects.exists())

    def test_worker_command_purges_expired_signup_records_only(self):
        now = timezone.now()
        expired = TenantSignupVerification.objects.create(
            email='expired@example.test',
            business_name='Expired ISP',
            owner_name='Expired Owner',
            password_hash='hashed-password',
            otp_hash='hashed-code',
            otp_expires_at=now - timedelta(seconds=1),
            last_sent_at=now - timedelta(minutes=11),
            send_window_started_at=now - timedelta(minutes=11),
        )
        current = TenantSignupVerification.objects.create(
            email='current@example.test',
            business_name='Current ISP',
            owner_name='Current Owner',
            password_hash='hashed-password',
            otp_hash='hashed-code',
            otp_expires_at=now + timedelta(minutes=1),
            last_sent_at=now,
            send_window_started_at=now,
        )

        call_command('purge_tenant_signup_verifications')

        self.assertFalse(TenantSignupVerification.objects.filter(pk=expired.pk).exists())
        self.assertTrue(TenantSignupVerification.objects.filter(pk=current.pk).exists())
