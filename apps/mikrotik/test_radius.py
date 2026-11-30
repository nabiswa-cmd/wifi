import datetime as dt
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.customers.models import Customer
from apps.mikrotik.configuration import generate_setup_script, prepare_radius_identity
from apps.mikrotik.models import (
    InternetSession, MikroTikJob, MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter, MikroTikSetup,
)
from apps.mikrotik.radius import sync_hotspot_account
from apps.mikrotik.services import connect_payment_device, connect_pppoe_subscription
from apps.packages.models import InternetPackage
from apps.mikrotik.credentials import pppoe_credentials
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant


@override_settings(
    ALLOWED_HOSTS=['*'],
    MIKROTIK_CREDENTIALS_KEY='radius-test-encryption-key',
    MIKROTIK_RADIUS_API_TOKEN='radius-api-test-token',
    MIKROTIK_RADIUS_SERVER_IP='10.77.0.1',
    MIKROTIK_VPN_ENDPOINT='vpn.example.test',
    MIKROTIK_VPN_SUBNET='10.77.0.0/16',
    MIKROTIK_WIREGUARD_PUBLIC_KEY='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    MIKROTIK_WIREGUARD_PORT=51820,
)
class CentralRadiusTests(TestCase):
    mac_address = 'AA:BB:CC:DD:EE:01'

    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='RADIUS tenant', slug='radius-tenant', primary_domain='radius.example.test',
        )
        with tenant_context(self.tenant):
            self.router = MikroTikRouter.objects.create(
                name='RADIUS router',
                host='',
                username='',
                password='',
                radius_vpn_address='10.77.0.2',
                radius_shared_secret='router-radius-secret',
                radius_hotspot_password='router-hotspot-secret',
                radius_wireguard_public_key='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
            )
            self.setup = MikroTikSetup.objects.create(
                router=self.router,
                access_backend=MikroTikSetup.AccessBackend.RADIUS,
                routeros_version=MikroTikSetup.RouterOSVersion.V7,
                service_mode=MikroTikSetup.ServiceMode.HOTSPOT,
                wan_interface='ether1',
                lan_interface='ether2',
            )
            self.profile = MikroTikProfile.objects.create(
                router=self.router,
                service_type=MikroTikProfile.ServiceType.HOTSPOT,
                profile_name='Hotspot 1 hour',
                rate_limit='2M/5M',
            )
            self.package = InternetPackage.objects.create(
                name='One hour',
                price=10,
                duration=1,
                duration_unit=InternetPackage.DurationUnit.HOURS,
                mikrotik_profile=self.profile,
            )
            self.customer = Customer.objects.create(
                full_name='RADIUS customer',
                phone_number='254712345678',
            )
            self.subscription = Subscription.objects.create(
                customer=self.customer,
                package=self.package,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(hours=1),
                mikrotik_username=self.mac_address,
            )
            self.account = sync_hotspot_account(self.router, self.mac_address)

    def _radius_headers(self):
        return {
            'HTTP_AUTHORIZATION': 'Bearer radius-api-test-token',
            'HTTP_HOST': self.tenant.primary_domain,
        }

    def test_radius_authorization_is_router_scoped_and_returns_time_limited_access(self):
        self.assertIsNotNone(self.account, 'Hotspot RADIUS account was not synced.')
        response = self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/authorize/',
            data=json.dumps({
                'User-Name': {'value': [self.mac_address.replace(':', '').lower()]},
                'Service-Type': {'value': ['Login-User']},
            }),
            content_type='application/json',
            **self._radius_headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            body.get('control', {}).get('Cleartext-Password'),
            self.mac_address,
            body,
        )
        self.assertEqual(body['reply']['Mikrotik-Rate-Limit'], '2M/5M')
        self.assertEqual(body['reply']['Mikrotik-Group'], 'Hotspot 1 hour')
        self.assertGreater(body['reply']['Session-Timeout'], 0)
        self.router.refresh_from_db()
        self.assertIsNotNone(self.router.last_radius_activity_at)

    def _authorize(self):
        return self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/authorize/',
            data=json.dumps({
                'User-Name': {'value': [self.mac_address.replace(':', '').lower()]},
                'Service-Type': {'value': ['Login-User']},
            }),
            content_type='application/json',
            **self._radius_headers(),
        )

    def test_suspended_tenant_still_serves_customers_who_already_paid(self):
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])

        body = self._authorize().json()

        self.assertEqual(body['control']['Cleartext-Password'], self.mac_address)
        # Service is bounded by what the customer paid for, never open-ended.
        self.assertLessEqual(body['reply']['Session-Timeout'], 3600)

    def test_suspended_tenant_does_not_serve_a_customer_whose_package_expired(self):
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])
        self.subscription.expiry_time = timezone.now() - dt.timedelta(seconds=1)
        self.subscription.save(update_fields=['expiry_time', 'updated_at'])

        self.assertEqual(self._authorize().json(), {'control': {'Auth-Type': 'Reject'}})

    def test_closed_tenant_never_authorizes(self):
        self.tenant.status = Tenant.Status.CLOSED
        self.tenant.save(update_fields=['status', 'updated_at'])

        # The host no longer resolves, and the authorizer refuses even if it were reached.
        self.assertEqual(self._authorize().status_code, 404)
        from apps.mikrotik.radius import authorize_radius_user
        self.assertIsNone(authorize_radius_user(self.router, {
            'User-Name': {'value': [self.mac_address.replace(':', '').lower()]},
            'Service-Type': {'value': ['Login-User']},
        }))

    @override_settings(SUSPENDED_TENANTS_HONOUR_PAID_ACCESS=False)
    def test_suspended_tenant_rejects_new_radius_authorization(self):
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])

        response = self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/authorize/',
            data=json.dumps({
                'User-Name': {'value': [self.mac_address.replace(':', '').lower()]},
                'Service-Type': {'value': ['Login-User']},
            }),
            content_type='application/json',
            **self._radius_headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'control': {'Auth-Type': 'Reject'}})

    def test_expired_subscription_is_rejected(self):
        self.subscription.expiry_time = timezone.now() - dt.timedelta(seconds=1)
        self.subscription.save(update_fields=['expiry_time', 'updated_at'])

        response = self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/authorize/',
            data=json.dumps({'User-Name': {'value': [self.mac_address]}}),
            content_type='application/json',
            **self._radius_headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'control': {'Auth-Type': 'Reject'}})

    def test_radius_accounting_creates_and_closes_real_sessions(self):
        base_url = f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/accounting/'
        attributes = {
            'User-Name': {'value': [self.mac_address]},
            'Service-Type': {'value': ['Login-User']},
            'Acct-Session-Id': {'value': ['session-123']},
            'Calling-Station-Id': {'value': ['AA-BB-CC-DD-EE-01']},
            'Framed-IP-Address': {'value': ['192.0.2.50']},
            'Acct-Input-Octets': {'value': [120]},
            'Acct-Output-Octets': {'value': [340]},
            'Acct-Status-Type': {'value': ['Start']},
        }
        started = self.client.post(
            base_url,
            data=json.dumps(attributes),
            content_type='application/json',
            **self._radius_headers(),
        )

        self.assertEqual(started.status_code, 204)
        session = InternetSession.objects.get(router=self.router, radius_session_id='session-123')
        original_login_time = session.login_time
        self.assertEqual(session.subscription, self.subscription)
        self.assertEqual(session.bytes_uploaded, 120)
        self.assertEqual(session.bytes_downloaded, 340)
        self.assertEqual(session.mac_address, self.mac_address)
        self.assertEqual(session.ip_address, '192.0.2.50')

        with tenant_context(self.tenant):
            renewed_subscription = Subscription.objects.create(
                customer=self.customer,
                package=self.package,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(hours=2),
                mikrotik_username=self.mac_address,
            )
            self.account.subscription = renewed_subscription
            self.account.save(update_fields=['subscription', 'updated_at'])

        attributes['Acct-Status-Type'] = {'value': ['Stop']}
        stopped = self.client.post(
            base_url,
            data=json.dumps(attributes),
            content_type='application/json',
            **self._radius_headers(),
        )

        self.assertEqual(stopped.status_code, 204)
        session.refresh_from_db()
        self.assertEqual(session.status, InternetSession.Status.CLOSED)
        self.assertEqual(session.subscription, self.subscription)
        self.assertEqual(session.login_time, original_login_time)
        self.assertIsNotNone(session.logout_time)

    def test_radius_interim_updates_rates_cumulative_totals_and_unique_identity(self):
        from unittest.mock import patch

        from apps.mikrotik.radius import _counter_delta

        base_url = f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/accounting/'
        start_time = timezone.now()
        attributes = {
            'User-Name': {'value': [self.mac_address]},
            'Service-Type': {'value': ['Login-User']},
            'Acct-Session-Id': {'value': ['session-unique-start']},
            'Acct-Unique-Session-Id': {'value': ['unique-session-123']},
            'Acct-Input-Octets': {'value': [100]},
            'Acct-Output-Octets': {'value': [200]},
            'Acct-Status-Type': {'value': ['Start']},
        }
        with patch('apps.mikrotik.radius.timezone.now', return_value=start_time):
            response = self.client.post(
                base_url,
                data=json.dumps(attributes),
                content_type='application/json',
                **self._radius_headers(),
            )
        self.assertEqual(response.status_code, 204)

        attributes['Acct-Session-Id'] = {'value': ['session-unique-interim']}
        attributes['Acct-Input-Octets'] = {'value': [1100]}
        attributes['Acct-Output-Octets'] = {'value': [2200]}
        attributes['Acct-Status-Type'] = {'value': ['Interim-Update']}
        with patch(
            'apps.mikrotik.radius.timezone.now',
            return_value=start_time + dt.timedelta(seconds=10),
        ):
            response = self.client.post(
                base_url,
                data=json.dumps(attributes),
                content_type='application/json',
                **self._radius_headers(),
            )
        self.assertEqual(response.status_code, 204)

        session = InternetSession.objects.get(
            router=self.router,
            radius_unique_session_id='unique-session-123',
        )
        self.assertEqual(session.radius_session_id, 'session-unique-interim')
        self.assertEqual(session.bytes_uploaded, 1100)
        self.assertEqual(session.bytes_downloaded, 2200)
        self.assertEqual(session.upload_rate_bps, 800)
        self.assertEqual(session.download_rate_bps, 1600)
        self.assertEqual(
            InternetSession.objects.filter(
                router=self.router,
                radius_unique_session_id='unique-session-123',
            ).count(),
            1,
        )
        self.assertEqual(_counter_delta(5, (2 ** 32) - 6), 11)

    def test_radius_api_requires_token(self):
        response = self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/authorize/',
            data='{}',
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(response.status_code, 401)

    def test_router_setup_prepares_private_identity_and_exports_server_files(self):
        with tenant_context(self.tenant):
            self.router.radius_vpn_address = None
            self.router.save(update_fields=['radius_vpn_address', 'updated_at'])
            self.router = prepare_radius_identity(self.router, MikroTikSetup.RouterOSVersion.V7)
            script = generate_setup_script(self.router, self.setup)

        self.assertIn('/interface wireguard add name="logicisp-vpn"', script)
        self.assertIn('use-radius=yes', script)
        self.assertIn('mac-auth-mode=mac-as-username-and-password', script)
        self.assertIn('mac-auth-password=""', script)
        self.assertNotIn(self.router.radius_hotspot_password, script)
        self.assertIn('/ip service set api disabled=yes', script)
        self.assertIn(self.router.radius_shared_secret, script)

        with tempfile.TemporaryDirectory() as output_dir:
            call_command('export_radius_config', directory=output_dir, verbosity=0)
            clients = Path(output_dir, 'clients.conf').read_text(encoding='utf-8')
            peers = Path(output_dir, 'wireguard-peers.conf').read_text(encoding='utf-8')
            self.assertIn(self.router.radius_vpn_address, clients)
            self.assertIn(self.router.radius_shared_secret, clients)
            self.assertIn(self.router.radius_wireguard_public_key, peers)

    def test_hotspot_account_uses_mac_as_password_without_a_router_shared_password(self):
        self.router.radius_hotspot_password = ''
        self.router.save(update_fields=['radius_hotspot_password', 'updated_at'])

        account = sync_hotspot_account(self.router, self.mac_address)

        self.assertIsNotNone(account)
        self.assertEqual(account.username, self.mac_address)
        self.assertEqual(account.password, self.mac_address)

    def test_legacy_shared_password_account_is_repaired_on_authorization(self):
        self.account.password = 'legacy-shared-password'
        self.account.save(update_fields=['password', 'updated_at'])

        body = self._authorize().json()

        self.account.refresh_from_db()
        self.assertEqual(body['control']['Cleartext-Password'], self.mac_address)
        self.assertEqual(self.account.password, self.mac_address)

    def test_radius_export_includes_static_l2tp_client_credentials(self):
        with tenant_context(self.tenant):
            router = MikroTikRouter.objects.create(
                name='RouterOS 6 router',
                host='',
                username='',
                password='',
                radius_vpn_address='10.77.0.3',
                radius_shared_secret='routeros6-radius-secret',
                radius_vpn_username='logicisp-routeros6',
                radius_vpn_password='routeros6-vpn-secret',
            )
            MikroTikSetup.objects.create(
                router=router,
                access_backend=MikroTikSetup.AccessBackend.RADIUS,
                routeros_version=MikroTikSetup.RouterOSVersion.V6,
                service_mode=MikroTikSetup.ServiceMode.HOTSPOT,
                wan_interface='ether1',
                lan_interface='ether2',
            )

        with tempfile.TemporaryDirectory() as output_dir:
            call_command('export_radius_config', directory=output_dir, verbosity=0)
            secrets_file = Path(output_dir, 'l2tp-secrets').read_text(encoding='utf-8')
            clients = Path(output_dir, 'clients.conf').read_text(encoding='utf-8')

        self.assertIn('logicisp-routeros6\t*\trouteros6-vpn-secret\t10.77.0.3', secrets_file)
        self.assertIn('ipaddr = 10.77.0.3', clients)

    def test_radius_api_does_not_authorize_another_router_with_same_username(self):
        other_tenant = Tenant.objects.create(name='Other RADIUS tenant', slug='other-radius')
        with tenant_context(other_tenant):
            other_router = MikroTikRouter.objects.create(
                name='Other router',
                host='',
                username='',
                password='',
                radius_vpn_address='10.78.0.2',
                radius_shared_secret='other-shared-secret',
                radius_hotspot_password='other-hotspot-secret',
            )

        response = self.client.post(
            f'/api/mikrotik/radius/{other_router.radius_nas_identifier.hex}/authorize/',
            data=json.dumps({'User-Name': {'value': [self.mac_address]}}),
            content_type='application/json',
            **self._radius_headers(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'control': {'Auth-Type': 'Reject'}})

    def test_successful_payment_provisions_hotspot_without_agent_job_or_fake_session(self):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=self.package.price,
                status=Payment.Status.SUCCESS,
            )
            subscription = Subscription.objects.create(
                customer=self.customer,
                package=self.package,
                payment=payment,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(hours=1),
            )
            request = RequestFactory().get('/billing/status/', {'mac': self.mac_address})
            warning = connect_payment_device(request, payment)

        self.assertIsNone(warning)
        self.assertTrue(MikroTikRadiusAccount.objects.filter(
            router=self.router,
            subscription=subscription,
            username=self.mac_address,
            is_enabled=True,
        ).exists())
        self.assertFalse(MikroTikJob.objects.filter(router=self.router).exists())
        self.assertFalse(InternetSession.objects.filter(
            router=self.router, radius_session_id='',
        ).exists())

    def test_hotspot_payment_status_uses_radius_accounting_not_agent_jobs(self):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=self.package.price,
                status=Payment.Status.SUCCESS,
                mac_address=self.mac_address,
            )
            subscription = Subscription.objects.create(
                customer=self.customer,
                package=self.package,
                payment=payment,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(hours=1),
            )
        status_url = f'{reverse("billing:payment_status", args=[payment.pk])}?mac={self.mac_address}'
        initial = self.client.get(status_url, HTTP_HOST=self.tenant.primary_domain)
        self.assertEqual(initial.status_code, 200)
        self.assertFalse(initial.json()['connected'])
        self.assertFalse(MikroTikRadiusAccount.objects.filter(
            router=self.router, subscription=subscription, username=self.mac_address,
        ).exists())

        self.assertIsNone(connect_payment_device(
            RequestFactory().get('/billing/status/', {'mac': self.mac_address}),
            payment,
        ))
        self.assertTrue(MikroTikRadiusAccount.objects.filter(
            router=self.router, subscription=subscription, username=self.mac_address,
        ).exists())

        accounting = self.client.post(
            f'/api/mikrotik/radius/{self.router.radius_nas_identifier.hex}/accounting/',
            data=json.dumps({
                'User-Name': {'value': [self.mac_address]},
                'Service-Type': {'value': ['Login-User']},
                'Acct-Session-Id': {'value': ['payment-flow-session']},
                'Acct-Status-Type': {'value': ['Start']},
            }),
            content_type='application/json',
            **self._radius_headers(),
        )
        self.assertEqual(accounting.status_code, 204)

        connected = self.client.get(status_url, HTTP_HOST=self.tenant.primary_domain)
        self.assertTrue(connected.json()['connected'])
        self.assertFalse(MikroTikJob.objects.filter(router=self.router).exists())

    @patch(
        'apps.billing.payment_services.mpesa.stk_query',
        return_value={
            'ResponseCode': '0',
            'ResultCode': '0',
            'CheckoutRequestID': 'radius-payment-checkout',
        },
    )
    def test_verified_callback_provisions_router_without_status_get(self, stk_query):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=self.package.price,
                status=Payment.Status.PENDING,
                checkout_request_id='radius-payment-checkout',
                mac_address=self.mac_address,
            )
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'radius-payment-checkout',
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 10},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'RADIUS123'},
                            {'Name': 'TransactionDate', 'Value': 20260101120000},
                        ],
                    },
                },
            },
        }

        response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
        )
        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.VERIFYING)

        with self.captureOnCommitCallbacks(execute=True):
            call_command('process_customer_payments')

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        stk_query.assert_called_once_with('radius-payment-checkout')
        subscription = Subscription.objects.get(payment=payment)
        self.assertTrue(MikroTikRadiusAccount.objects.filter(
            router=self.router,
            subscription=subscription,
            username=self.mac_address,
            is_enabled=True,
        ).exists())

    def test_pppoe_subscription_is_provisioned_in_radius_without_agent_job(self):
        with tenant_context(self.tenant):
            profile = MikroTikProfile.objects.create(
                router=self.router,
                service_type=MikroTikProfile.ServiceType.PPPOE,
                profile_name='Residential',
            )
            package = InternetPackage.objects.create(
                name='PPPoE hour',
                price=20,
                duration=1,
                duration_unit=InternetPackage.DurationUnit.HOURS,
                mikrotik_profile=profile,
            )
            self.setup.service_mode = MikroTikSetup.ServiceMode.PPPOE
            self.setup.save(update_fields=['service_mode', 'updated_at'])
            subscription = Subscription.objects.create(
                customer=self.customer,
                package=package,
                status=Subscription.Status.ACTIVE,
                activation_time=timezone.now(),
                expiry_time=timezone.now() + dt.timedelta(hours=1),
            )
            warning = connect_pppoe_subscription(subscription)
            username, password = pppoe_credentials(subscription)

        self.assertIsNone(warning)
        account = MikroTikRadiusAccount.objects.get(
            router=self.router, service_type=MikroTikRadiusAccount.ServiceType.PPPOE,
            username=username,
        )
        self.assertEqual(account.password, password)
        self.assertEqual(account.subscription, subscription)
        self.assertFalse(MikroTikJob.objects.filter(router=self.router).exists())
