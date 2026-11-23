import datetime as dt
from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.customers.models import Customer
from apps.mikrotik.models import (
    MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter, MikroTikSetup,
)
from apps.mikrotik.radius import authorize_radius_user
from apps.mikrotik.services import package_delivery_problem
from apps.packages.models import InternetPackage
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant

MAC = '82:97:22:D1:23:56'   # a private (locally administered) address, as in the reported log


@override_settings(
    ALLOWED_HOSTS=['*'], SECURE_SSL_REDIRECT=False,
    MIKROTIK_CREDENTIALS_KEY='paid-no-connection-key',
)
class PaidButNotConnectedTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Paid ISP', slug='paid-isp', primary_domain='paid.test')
        with tenant_context(self.tenant):
            self.router = MikroTikRouter.objects.create(
                name='Paid router', host='', username='', password='',
                radius_vpn_address='10.77.0.9', radius_shared_secret='s',
                radius_hotspot_password='hotspot-secret',
            )
            MikroTikSetup.objects.create(
                router=self.router, access_backend=MikroTikSetup.AccessBackend.RADIUS,
                routeros_version=MikroTikSetup.RouterOSVersion.V7,
                service_mode=MikroTikSetup.ServiceMode.HOTSPOT,
                wan_interface='ether1', lan_interface='ether2',
            )
            self.profile = MikroTikProfile.objects.create(
                router=self.router, service_type=MikroTikProfile.ServiceType.HOTSPOT,
                profile_name='1 hour', rate_limit='2M/5M',
            )
            self.package = InternetPackage.objects.create(
                name='One hour', price=10, duration=1,
                duration_unit=InternetPackage.DurationUnit.HOURS, mikrotik_profile=self.profile,
            )
            self.customer = Customer.objects.create(full_name='Paid', phone_number='254712345678')

    def _paid_subscription(self, mac=MAC):
        with tenant_context(self.tenant):
            return Subscription.objects.create(
                customer=self.customer, package=self.package, status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(), expiry_time=timezone.now() + dt.timedelta(hours=1),
                mikrotik_username=mac,
            )

    def _login(self):
        # RouterOS sends the MAC (as the username) in its own format.
        return authorize_radius_user(self.router, {
            'User-Name': {'value': [MAC.lower().replace(':', '-')]},
            'Service-Type': {'value': ['Login-User']},
        })

    # -- the customer paid, but the RADIUS account row was never written ------------
    def test_a_paid_device_with_no_account_row_is_let_in_instead_of_rejected(self):
        self._paid_subscription()
        self.assertFalse(MikroTikRadiusAccount._base_manager.filter(router=self.router).exists())

        reply = self._login()

        self.assertIsNotNone(reply, 'a customer with a live paid subscription must not be rejected')
        self.assertEqual(reply['control']['Cleartext-Password'], 'hotspot-secret')
        self.assertEqual(reply['reply']['Mikrotik-Group'], '1 hour')
        self.assertLessEqual(reply['reply']['Session-Timeout'], 3600)

    def test_a_device_that_never_paid_is_still_rejected(self):
        self.assertIsNone(self._login())

    def test_a_different_device_than_the_one_paid_for_is_rejected(self):
        self._paid_subscription(mac='AA:BB:CC:DD:EE:01')   # paid from another MAC
        self.assertIsNone(self._login())

    def test_an_expired_subscription_is_rejected(self):
        sub = self._paid_subscription()
        Subscription._base_manager.filter(pk=sub.pk).update(expiry_time=timezone.now() - dt.timedelta(seconds=1))
        self.assertIsNone(self._login())

    # -- never take money for access that cannot be delivered ------------------------
    def test_delivery_problem_detects_unmapped_and_unbound_packages(self):
        self.assertEqual(package_delivery_problem(self.package, MAC), '')
        self.assertEqual(package_delivery_problem(self.package, ''), 'no_device')
        with tenant_context(self.tenant):
            unmapped = InternetPackage.objects.create(
                name='Unmapped', price=20, duration=1, duration_unit=InternetPackage.DurationUnit.HOURS,
            )
        self.assertEqual(package_delivery_problem(unmapped, MAC), 'not_mapped')
        MikroTikRouter._base_manager.filter(pk=self.router.pk).update(is_active=False)
        self.package.refresh_from_db()
        self.assertEqual(package_delivery_problem(self.package, MAC), 'not_mapped')

    def test_purchase_of_an_unmapped_package_is_refused_before_any_charge(self):
        with tenant_context(self.tenant):
            unmapped = InternetPackage.objects.create(
                name='Unmapped', price=20, duration=1, duration_unit=InternetPackage.DurationUnit.HOURS,
            )
        response = Client().post(
            f'/billing/buy/{unmapped.pk}/', {'phone_number': '0712345678', 'mac': MAC},
            HTTP_HOST=self.tenant.primary_domain, HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('not been charged', response.json()['error'])
        self.assertEqual(Payment._base_manager.filter(package=unmapped).count(), 0)

    def test_hotspot_purchase_without_a_device_mac_is_refused_before_any_charge(self):
        response = Client().post(
            f'/billing/buy/{self.package.pk}/', {'phone_number': '0712345678'},
            HTTP_HOST=self.tenant.primary_domain, HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("couldn't detect your device", response.json()['error'])
        self.assertEqual(Payment._base_manager.filter(package=self.package).count(), 0)

    # -- the diagnostic command -------------------------------------------------------
    def _diagnose(self, mac=MAC):
        out = StringIO()
        call_command('diagnose_hotspot_mac', mac=mac, router_id=self.router.pk, stdout=out)
        return out.getvalue()

    def test_diagnose_explains_a_mac_that_never_paid_and_notes_the_private_address(self):
        report = self._diagnose()
        self.assertIn('locally administered', report)
        self.assertIn('RADIUS would REJECT', report)
        self.assertIn('No paid subscription is bound to this MAC', report)

    def test_diagnose_reports_an_unmapped_package_as_the_cause(self):
        with tenant_context(self.tenant):
            unmapped = InternetPackage.objects.create(
                name='Unmapped', price=20, duration=1, duration_unit=InternetPackage.DurationUnit.HOURS,
            )
            Subscription.objects.create(
                customer=self.customer, package=unmapped, status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(), expiry_time=timezone.now() + dt.timedelta(hours=1),
                mikrotik_username=MAC,
            )
        report = self._diagnose()
        self.assertIn('is not linked to any router profile', report)
        self.assertIn('RADIUS would REJECT', report)

    def test_diagnose_is_read_only_and_reports_acceptance_for_a_paid_device(self):
        self._paid_subscription()
        report = self._diagnose()
        self.assertIn('RADIUS WOULD ACCEPT', report)
        self.assertFalse(
            MikroTikRadiusAccount._base_manager.filter(router=self.router).exists(),
            'the diagnostic must not create the account it is inspecting',
        )
