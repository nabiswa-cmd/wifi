import io
import json
import zipfile
from datetime import timedelta

from django.test import TestCase
from django.test import RequestFactory
from django.urls import reverse
from django.test import override_settings
from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import Role, StaffProfile, User
from apps.packages.models import InternetPackage
from apps.tenants.models import Tenant, TenantMembership

from .configuration import generate_setup_script
from .forms import MikroTikSetupForm
from .models import MikroTikJob, MikroTikProfile, MikroTikRouter, MikroTikSetup


@override_settings(ALLOWED_HOSTS=['*'])
class RouterAgentIsolationTests(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(
            name='Router Tenant A', slug='router-tenant-a', primary_domain='router-a.example.test',
        )
        self.tenant_b = Tenant.objects.create(
            name='Router Tenant B', slug='router-tenant-b', primary_domain='router-b.example.test',
        )
        self.router_a = self._make_router(self.tenant_a, 'Router A')
        self.router_b = self._make_router(self.tenant_b, 'Router B')
        self.token_a = self.router_a.issue_agent_token()
        self.router_a.save(update_fields=['agent_token_hash'])
        self.token_b = self.router_b.issue_agent_token()
        self.router_b.save(update_fields=['agent_token_hash'])
        self.job_a = MikroTikJob.objects.create(
            router=self.router_a, job_type=MikroTikJob.JobType.BYPASS_MAC, payload={'mac_address': 'AA:00:00:00:00:01'},
        )
        self.job_b = MikroTikJob.objects.create(
            router=self.router_b, job_type=MikroTikJob.JobType.BYPASS_MAC, payload={'mac_address': 'AA:00:00:00:00:02'},
        )

    def _make_router(self, tenant, name):
        return MikroTikRouter.objects.create(
            tenant=tenant, name=name, host='192.0.2.1', username='agent', password='test-password',
        )

    def _headers(self, router, token):
        return {
            'HTTP_HOST': router.tenant.primary_domain,
            'HTTP_AUTHORIZATION': f'Bearer {token}',
            'HTTP_X_MIKROTIK_ROUTER_ID': str(router.id),
        }

    def test_agent_lists_jobs_for_its_router_only(self):
        response = self.client.get(
            '/api/mikrotik/jobs/pending/?wait=0', **self._headers(self.router_a, self.token_a),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([job['id'] for job in response.json()['jobs']], [self.job_a.id])

    def test_agent_cannot_complete_another_routers_job(self):
        response = self.client.post(
            f'/api/mikrotik/jobs/{self.job_b.id}/complete/',
            data=json.dumps({'status': 'DONE'}),
            content_type='application/json',
            **self._headers(self.router_a, self.token_a),
        )
        self.assertEqual(response.status_code, 404)
        self.job_b.refresh_from_db()
        self.assertEqual(self.job_b.status, MikroTikJob.Status.PENDING)

    def test_invalid_token_is_rejected(self):
        response = self.client.post(
            '/api/mikrotik/heartbeat/',
            data=json.dumps({}),
            content_type='application/json',
            **self._headers(self.router_a, 'invalid-token'),
        )
        self.assertEqual(response.status_code, 401)

    def test_router_token_cannot_be_replayed_on_another_tenant_host(self):
        response = self.client.get(
            '/api/mikrotik/jobs/pending/?wait=0',
            HTTP_HOST=self.tenant_b.primary_domain,
            HTTP_AUTHORIZATION=f'Bearer {self.token_a}',
            HTTP_X_MIKROTIK_ROUTER_ID=str(self.router_a.id),
        )
        self.assertEqual(response.status_code, 401)

    @override_settings(MIKROTIK_AGENT_API_KEY='legacy-shared-secret')
    def test_legacy_shared_key_is_disabled_when_multiple_tenants_exist(self):
        response = self.client.get(
            '/api/mikrotik/jobs/pending/?wait=0',
            HTTP_HOST=self.tenant_a.primary_domain,
            HTTP_AUTHORIZATION='Bearer legacy-shared-secret',
        )
        self.assertEqual(response.status_code, 401)

    def test_heartbeat_updates_only_authenticated_router(self):
        response = self.client.post(
            '/api/mikrotik/heartbeat/',
            data=json.dumps({'active_users': [{'name': 'guest'}]}),
            content_type='application/json',
            **self._headers(self.router_a, self.token_a),
        )
        self.assertEqual(response.status_code, 200)
        self.router_a.refresh_from_db()
        self.router_b.refresh_from_db()
        self.assertIsNotNone(self.router_a.last_checked_at)
        self.assertIsNone(self.router_b.last_checked_at)
        self.assertEqual(self.router_a.cached_active_users, [{'name': 'guest'}])
        self.assertEqual(self.router_b.cached_active_users, [])

    def test_router_status_api_is_tenant_scoped_and_excludes_credentials(self):
        role = Role.objects.get(name=Role.RoleName.SUPER_ADMIN)
        user = User.objects.create_user(
            username='router-status-admin',
            password='strong-test-password',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=user, role=role)
        TenantMembership.objects.create(tenant=self.tenant_a, user=user, role=role)
        self.router_a.last_checked_at = timezone.now()
        self.router_a.cached_active_users = [{'name': 'guest'}]
        self.router_a.cached_active_sessions = [{'id': 'session-1'}]
        self.router_a.save(update_fields=[
            'last_checked_at', 'cached_active_users', 'cached_active_sessions',
        ])
        self.client.force_login(user)

        response = self.client.get('/api/mikrotik/routers/', HTTP_HOST=self.tenant_a.primary_domain)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        routers = payload['results'] if isinstance(payload, dict) else payload
        self.assertEqual([item['id'] for item in routers], [self.router_a.pk])
        self.assertEqual(routers[0]['health']['status'], 'ONLINE')
        self.assertEqual(routers[0]['health']['active_users'], 1)
        self.assertEqual(routers[0]['health']['active_sessions'], 1)
        self.assertNotIn('password', routers[0])


class RouterSetupConfigurationTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Setup Tenant', slug='setup-tenant')
        self.router = MikroTikRouter.objects.create(
            tenant=self.tenant, name='Office Router', host='192.0.2.10',
            username='agent', password='test-password',
        )

    def test_preview_uses_selected_interfaces_and_does_not_reset_router(self):
        self.router.api_port = 8877
        self.router.use_ssl = True
        setup = MikroTikSetup(
            router=self.router,
            access_backend=MikroTikSetup.AccessBackend.AGENT,
            wan_interface='ether1',
            lan_interface='ether2',
            service_mode=MikroTikSetup.ServiceMode.BOTH,
        )
        script = generate_setup_script(self.router, setup)
        self.assertIn('interface="ether1"', script)
        self.assertIn('interface="ether2"', script)
        self.assertIn('/ip hotspot add', script)
        self.assertIn('/interface pppoe-server server add', script)
        self.assertIn('/ip service set api-ssl port=8877', script)
        self.assertIn('/ip service set api disabled=yes', script)
        self.assertNotIn('/system reset', script)

    def test_form_rejects_same_wan_and_lan_and_routeros_injection(self):
        form = MikroTikSetupForm(data={
            'routeros_version': '7',
            'service_mode': 'HOTSPOT',
            'access_backend': 'AGENT',
            'wan_mode': 'DHCP',
            'wan_interface': 'ether1; /system reset',
            'lan_interface': 'ether1',
            'bridge_name': 'br-wifi',
            'lan_address': '10.20.0.1/24',
            'dhcp_range': '10.20.0.10-10.20.0.254',
            'dns_servers': '1.1.1.1,8.8.8.8',
            'hotspot_dns_name': 'wifi.example.net',
            'pppoe_service_name': 'logic-pppoe',
            'pppoe_pool_range': '10.30.0.10-10.30.0.254',
            'pppoe_local_address': '10.30.0.1/24',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('wan_interface', form.errors)

    def test_routeros6_central_radius_is_rejected(self):
        data = {
            'routeros_version': '6',
            'service_mode': 'HOTSPOT',
            'access_backend': 'RADIUS',
            'wan_mode': 'DHCP',
            'wan_interface': 'ether1',
            'lan_interface': 'ether2',
            'bridge_name': 'br-wifi',
            'lan_address': '10.20.0.1/24',
            'dhcp_range': '10.20.0.10-10.20.0.254',
            'dns_servers': '1.1.1.1,8.8.8.8',
            'hotspot_dns_name': 'wifi.example.net',
            'pppoe_service_name': 'logic-pppoe',
            'pppoe_pool_range': '10.30.0.10-10.30.0.254',
            'pppoe_local_address': '10.30.0.1/24',
        }

        form = MikroTikSetupForm(data=data)

        self.assertFalse(form.is_valid())
        self.assertIn(
            'RouterOS 6 uses the on-site agent',
            str(form.errors['access_backend']),
        )

    def test_form_rejects_invalid_dhcp_ranges_without_raising(self):
        form = MikroTikSetupForm(data={
            'routeros_version': '7',
            'service_mode': 'HOTSPOT',
            'access_backend': 'AGENT',
            'wan_mode': 'DHCP',
            'wan_interface': 'ether1',
            'lan_interface': 'ether2',
            'bridge_name': 'br-wifi',
            'lan_address': '10.20.0.1/24',
            'dhcp_range': 'not-a-range',
            'dns_servers': '1.1.1.1',
            'hotspot_dns_name': 'wifi.example.net',
            'pppoe_service_name': 'logic-pppoe',
            'pppoe_pool_range': '10.30.0.10-10.30.0.254',
            'pppoe_local_address': '10.30.0.1/24',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('dhcp_range', form.errors)

    def test_hotspot_profile_seed_preserves_pppoe_package_mapping(self):
        pppoe_profile = MikroTikProfile.objects.create(
            router=self.router,
            service_type=MikroTikProfile.ServiceType.PPPOE,
            profile_name='1 Hour',
        )
        package = InternetPackage.objects.create(
            tenant=self.tenant,
            name='PPPoE hour',
            price=10,
            duration=1,
            duration_unit=InternetPackage.DurationUnit.HOURS,
            mikrotik_profile=pppoe_profile,
        )

        call_command('create_mikrotik_profiles', router_id=self.router.id, verbosity=0)

        package.refresh_from_db()
        self.assertEqual(package.mikrotik_profile_id, pppoe_profile.id)
        self.assertEqual(
            MikroTikProfile.objects.filter(router=self.router, profile_name='1 Hour').count(),
            2,
        )

    def test_router_access_uses_tenant_role_not_global_staff_role(self):
        from .views import _can_manage_routers

        super_admin = Role.objects.get(name=Role.RoleName.SUPER_ADMIN)
        operator = Role.objects.get(name=Role.RoleName.OPERATOR)
        user = User.objects.create_user(
            username='tenant-operator', password='test-password', is_staff_account=True,
        )
        StaffProfile.objects.create(user=user, role=super_admin)
        TenantMembership.objects.create(tenant=self.tenant, user=user, role=operator)
        request = RequestFactory().get('/')
        request.user = user
        request.tenant = self.tenant

        self.assertFalse(_can_manage_routers(request))


@override_settings(ALLOWED_HOSTS=['*'])
class RouterSetupPageTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Wizard Tenant', slug='wizard-tenant', primary_domain='wizard.example.test',
        )
        self.admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        self.user = User.objects.create_user(
            username='router-admin', password='test-password', is_staff_account=True,
        )
        StaffProfile.objects.create(user=self.user, role=self.admin_role)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=self.admin_role)
        self.client.force_login(self.user)
        self.host = {'HTTP_HOST': self.tenant.primary_domain}

    def _form_data(self):
        return {
            'name': 'Wizard Router',
            'host': '192.0.2.20',
            'api_port': '8728',
            'username': 'logic-agent',
            'password': 'router-secret',
            'is_active': 'on',
            'routeros_version': '7',
            'service_mode': 'HOTSPOT',
            'access_backend': 'AGENT',
            'wan_mode': 'DHCP',
            'wan_interface': 'ether1',
            'wan_address': '',
            'wan_gateway': '',
            'lan_interface': 'ether2',
            'bridge_name': 'br-wifi',
            'lan_address': '10.20.0.1/24',
            'dhcp_range': '10.20.0.10-10.20.0.254',
            'dns_servers': '1.1.1.1,8.8.8.8',
            'hotspot_dns_name': 'wifi.example.net',
            'pppoe_service_name': 'logic-pppoe',
            'pppoe_pool_range': '10.30.0.10-10.30.0.254',
            'pppoe_local_address': '10.30.0.1/24',
        }

    def test_new_router_setup_defaults_to_central_radius_without_agent_fields(self):
        response = self.client.get(reverse('core:router_setup'), **self.host)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['setup_form']['access_backend'].value(),
            MikroTikSetup.AccessBackend.RADIUS,
        )
        self.assertEqual(response.context['setup_form']['wan_interface'].value(), 'ether1')
        self.assertEqual(response.context['setup_form']['lan_interface'].value(), 'ether2')
        self.assertEqual(response.context['setup_form']['hotspot_dns_name'].value(), 'login.hotspot')
        self.assertFalse(response.context['router_form'].fields['host'].required)
        self.assertContains(response, 'Central RADIUS is the recommended RouterOS 7 setup')
        self.assertContains(response, 'RouterOS 6 uses the on-site agent')
        self.assertContains(response, 'leave WAN address and gateway empty')

    def test_router_create_shows_one_time_token_and_safe_preview(self):
        response = self.client.post(
            reverse('core:router_setup'), data=self._form_data(), **self.host,
        )
        self.assertEqual(response.status_code, 200)
        router = MikroTikRouter.objects.get(name='Wizard Router')
        self.assertEqual(router.tenant, self.tenant)
        self.assertTrue(router.agent_token_hash)
        self.assertContains(response, 'MIKROTIK_ROUTER_ID')
        self.assertContains(response, 'MIKROTIK_HOST=192.0.2.20')
        self.assertContains(response, '/ip hotspot add')
        self.assertNotContains(response, 'router-secret')

    @override_settings(
        MIKROTIK_RADIUS_API_TOKEN='test-radius-api-token',
        MIKROTIK_RADIUS_SERVER_IP='10.77.0.1',
        MIKROTIK_VPN_ENDPOINT='vpn.example.test',
        MIKROTIK_VPN_SUBNET='10.77.0.0/16',
        MIKROTIK_WIREGUARD_PUBLIC_KEY='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
        MIKROTIK_WIREGUARD_PORT=51820,
    )
    def test_radius_router_setup_needs_no_lan_agent_credentials(self):
        data = self._form_data()
        data.update({'access_backend': 'RADIUS'})
        data.pop('host')
        data.pop('username')
        data.pop('password')

        response = self.client.post(reverse('core:router_setup'), data=data, **self.host)

        self.assertEqual(response.status_code, 200)
        router = MikroTikRouter.objects.get(name='Wizard Router')
        self.assertEqual(router.host, '')
        self.assertEqual(router.username, '')
        self.assertFalse(router.agent_token_hash)
        self.assertTrue(router.radius_shared_secret)
        self.assertIn('/interface wireguard add', response.context['setup_script'])
        self.assertFalse(response.context['agent_token'])

    def test_hotspot_login_download_uses_this_tenants_portal(self):
        router = MikroTikRouter.objects.create(
            tenant=self.tenant, name='Portal router', host='',
        )
        MikroTikSetup.objects.create(
            router=router,
            access_backend=MikroTikSetup.AccessBackend.RADIUS,
            service_mode=MikroTikSetup.ServiceMode.HOTSPOT,
            wan_interface='ether1',
            lan_interface='ether2',
        )

        response = self.client.get(
            reverse('core:download_router_hotspot_login', args=[router.pk]),
            secure=True,
            **self.host,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="login.html"')
        page = response.content.decode()
        self.assertIn('https://wizard.example.test/', page)
        self.assertIn('name="mac" value="$(mac)"', page)
        self.assertIn('name="link" value="$(link-login-only)"', page)

    def test_hotspot_login_download_cannot_cross_tenant_boundary(self):
        other_tenant = Tenant.objects.create(
            name='Other Wizard Tenant', slug='other-wizard-tenant',
            primary_domain='other-wizard.example.test',
        )
        router = MikroTikRouter.objects.create(
            tenant=other_tenant, name='Other portal router', host='',
        )
        MikroTikSetup.objects.create(
            router=router,
            access_backend=MikroTikSetup.AccessBackend.RADIUS,
            service_mode=MikroTikSetup.ServiceMode.HOTSPOT,
            wan_interface='ether1',
            lan_interface='ether2',
        )

        response = self.client.get(
            reverse('core:download_router_hotspot_login', args=[router.pk]),
            **self.host,
        )

        self.assertEqual(response.status_code, 404)

    def test_customer_portal_shows_only_current_tenant_packages(self):
        InternetPackage.objects.create(
            tenant=self.tenant,
            name='Wizard tenant Wi-Fi',
            price=10,
            duration=1,
        )
        other_tenant = Tenant.objects.create(
            name='Other Wizard Tenant', slug='other-wizard-tenant',
            primary_domain='other-wizard.example.test',
        )
        InternetPackage.objects.create(
            tenant=other_tenant,
            name='Other tenant Wi-Fi',
            price=20,
            duration=1,
        )

        response = self.client.get(
            '/?mac=AA%3ABB%3ACC%3ADD%3AEE%3A01&link=https%3A%2F%2Frouter.example%2Flogin',
            **self.host,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Wizard tenant Wi-Fi')
        self.assertNotContains(response, 'Other tenant Wi-Fi')
        self.assertEqual(response.context['hotspot_mac'], 'AA:BB:CC:DD:EE:01')

    def test_api_port_out_of_range_is_rejected(self):
        data = self._form_data()
        data['api_port'] = '65536'
        response = self.client.post(
            reverse('core:router_setup'), data=data, **self.host,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('api_port', response.context['router_form'].errors)
        self.assertFalse(MikroTikRouter.objects.exists())

    def test_tenant_admin_can_download_agent_package_without_secrets(self):
        response = self.client.get(
            reverse('core:download_router_agent'), **self.host,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertSetEqual(
                set(archive.namelist()),
                {
                    'agent/agent.py',
                    'agent/requirements.txt',
                    'agent/.env.example',
                    'agent/README.md',
                    'agent/nabiswa-agent.service',
                },
            )
            package_content = b''.join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(b'router-secret', package_content)

    def test_operator_cannot_download_agent_package(self):
        operator_role = Role.objects.get(name=Role.RoleName.OPERATOR)
        operator = User.objects.create_user(
            username='router-operator', password='test-password', is_staff_account=True,
        )
        StaffProfile.objects.create(user=operator, role=operator_role)
        TenantMembership.objects.create(tenant=self.tenant, user=operator, role=operator_role)
        self.client.force_login(operator)

        response = self.client.get(
            reverse('core:download_router_agent'), **self.host,
        )

        self.assertEqual(response.status_code, 403)

    def test_router_page_reports_stale_agent_as_not_connected(self):
        router = MikroTikRouter.objects.create(
            tenant=self.tenant,
            name='Status Router',
            host='192.0.2.30',
            username='logic-agent',
            password='router-secret',
            last_connection_status=MikroTikRouter.ConnectionStatus.CONNECTED,
            last_checked_at=timezone.now(),
        )

        url = f"{reverse('core:router_setup')}?router={router.pk}"
        response = self.client.get(url, HTTP_HOST=self.tenant.primary_domain, secure=True)
        self.assertContains(response, '<strong>Connected</strong>', html=True)

        router.last_checked_at = timezone.now() - timedelta(seconds=61)
        router.save(update_fields=['last_checked_at'])
        response = self.client.get(url, HTTP_HOST=self.tenant.primary_domain, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<strong>Not connected</strong>', html=True)
        self.assertContains(response, 'may be offline')
        self.assertFalse(response.context['agent_status'].connected)

    def test_token_rotation_invalidates_the_previous_token(self):
        response = self.client.post(
            reverse('core:router_setup'), data=self._form_data(), **self.host,
        )
        self.assertEqual(response.status_code, 200)
        router = MikroTikRouter.objects.get(name='Wizard Router')
        old_hash = router.agent_token_hash
        old_token = response.context['agent_token']
        response = self.client.post(
            reverse('core:rotate_router_agent_token', args=[router.id]), **self.host,
        )
        self.assertEqual(response.status_code, 200)
        router.refresh_from_db()
        self.assertNotEqual(router.agent_token_hash, old_hash)
        self.assertContains(response, 'MIKROTIK_AGENT_API_KEY')
        old_credential = self.client.get(
            '/api/mikrotik/jobs/pending/?wait=0',
            HTTP_HOST=self.tenant.primary_domain,
            HTTP_AUTHORIZATION=f'Bearer {old_token}',
            HTTP_X_MIKROTIK_ROUTER_ID=str(router.id),
        )
        self.assertEqual(old_credential.status_code, 401)
