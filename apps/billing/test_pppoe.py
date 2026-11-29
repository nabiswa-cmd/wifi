import datetime as dt

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.customers.models import Customer
from apps.mikrotik.models import (
    MikroTikJob, MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter, MikroTikSetup,
)
from apps.mikrotik.services import connect_payment_device
from apps.packages.models import InternetPackage
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant
from apps.vouchers.models import Voucher


@override_settings(MIKROTIK_CREDENTIALS_KEY='test-pppoe-credentials-key')
class PPPoECredentialDeliveryTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='PPPoE Test', slug='pppoe-test', primary_domain='testserver',
        )
        with tenant_context(self.tenant):
            self.router = MikroTikRouter.objects.create(
                name='PPPoE router', host='192.0.2.10', username='agent', password='router-password',
            )
            MikroTikSetup.objects.create(
                router=self.router, wan_interface='ether1', lan_interface='ether2',
                access_backend=MikroTikSetup.AccessBackend.AGENT,
                service_mode=MikroTikSetup.ServiceMode.PPPOE,
            )
            self.profile = MikroTikProfile.objects.create(
                router=self.router, service_type=MikroTikProfile.ServiceType.PPPOE,
                profile_name='residential',
            )
            self.package = InternetPackage.objects.create(
                name='PPPoE Day', price=100, duration=1,
                duration_unit=InternetPackage.DurationUnit.DAYS,
                mikrotik_profile=self.profile,
            )
            self.customer = Customer.objects.create(
                full_name='Test Customer', phone_number='254712345678',
            )

    def _active_subscription(self, payment=None, voucher=None):
        with tenant_context(self.tenant):
            return Subscription.objects.create(
                customer=self.customer,
                package=self.package,
                payment=payment,
                voucher=voucher,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(days=1),
            )

    def test_payment_status_requires_token_and_releases_credentials_after_agent_done(self):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                customer=self.customer, package=self.package, phone_number=self.customer.phone_number,
                amount=self.package.price, status=Payment.Status.SUCCESS,
            )
        subscription = self._active_subscription(payment=payment)
        token = payment.issue_access_token()
        payment.save(update_fields=['access_token_hash', 'updated_at'])

        url = reverse('billing:payment_status', args=[payment.pk])
        self.assertEqual(self.client.get(url, HTTP_HOST='testserver').status_code, 403)

        pending = self.client.get(
            url, HTTP_HOST='testserver', HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(pending.status_code, 200)
        self.assertFalse(pending.json()['credentials_ready'])
        self.assertNotIn('pppoe_password', pending.json())
        self.assertFalse(MikroTikJob.objects.filter(
            job_type=MikroTikJob.JobType.CREATE_PPPOE_SECRET,
        ).exists())

        self.assertIsNone(connect_payment_device(RequestFactory().get('/billing/status/'), payment))
        subscription.refresh_from_db()
        job = MikroTikJob.objects.get(job_type=MikroTikJob.JobType.CREATE_PPPOE_SECRET)
        self.assertEqual(job.payload['username'], subscription.mikrotik_username)
        MikroTikJob.objects.filter(pk=job.pk).update(status=MikroTikJob.Status.DONE)

        ready = self.client.get(
            url, HTTP_HOST='testserver', HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertTrue(ready.json()['credentials_ready'])
        self.assertEqual(ready.json()['pppoe_username'], job.payload['username'])
        self.assertTrue(ready.json()['pppoe_password'])

    def test_voucher_status_requires_token_and_releases_credentials_after_agent_done(self):
        voucher = Voucher.objects.create(code='PPPOEVOUCHER', package=self.package)
        response = self.client.post(
            reverse('vouchers:redeem'), {
                'voucher_code': voucher.code, 'voucher_phone': self.customer.phone_number,
            }, HTTP_HOST='testserver',
        )
        self.assertEqual(response.status_code, 200)
        token = response.json()['access_token']
        self.assertEqual(response.json()['access_type'], 'PPPOE')

        url = reverse('vouchers:status', args=[voucher.pk])
        self.assertEqual(self.client.get(url, HTTP_HOST='testserver').status_code, 403)

        pending = self.client.get(
            url, HTTP_HOST='testserver', HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertFalse(pending.json()['credentials_ready'])
        self.assertNotIn('pppoe_password', pending.json())

        job = MikroTikJob.objects.get(job_type=MikroTikJob.JobType.CREATE_PPPOE_SECRET)
        MikroTikJob.objects.filter(pk=job.pk).update(status=MikroTikJob.Status.DONE)
        ready = self.client.get(
            url, HTTP_HOST='testserver', HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertTrue(ready.json()['credentials_ready'])
        self.assertEqual(ready.json()['pppoe_username'], job.payload['username'])
        self.assertTrue(ready.json()['pppoe_password'])

    def test_radius_pppoe_credentials_are_released_without_agent_job(self):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=self.package.price,
                status=Payment.Status.SUCCESS,
            )
        subscription = self._active_subscription(payment=payment)
        token = payment.issue_access_token()
        payment.save(update_fields=['access_token_hash', 'updated_at'])
        with tenant_context(self.tenant):
            setup = self.router.setup
            setup.access_backend = MikroTikSetup.AccessBackend.RADIUS
            setup.save(update_fields=['access_backend', 'updated_at'])

        response = self.client.get(
            reverse('billing:payment_status', args=[payment.pk]),
            HTTP_HOST=self.tenant.primary_domain,
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['credentials_ready'])
        self.assertFalse(MikroTikRadiusAccount.objects.filter(
            router=self.router, subscription=subscription, is_enabled=True,
        ).exists())

        self.assertIsNone(connect_payment_device(RequestFactory().get('/billing/status/'), payment))
        response = self.client.get(
            reverse('billing:payment_status', args=[payment.pk]),
            HTTP_HOST=self.tenant.primary_domain,
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertTrue(response.json()['credentials_ready'])
        subscription.refresh_from_db()
        self.assertEqual(response.json()['pppoe_username'], subscription.mikrotik_username)
        self.assertTrue(response.json()['pppoe_password'])
        self.assertTrue(MikroTikRadiusAccount.objects.filter(
            router=self.router, subscription=subscription, is_enabled=True,
        ).exists())
        self.assertFalse(MikroTikJob.objects.filter(router=self.router).exists())
