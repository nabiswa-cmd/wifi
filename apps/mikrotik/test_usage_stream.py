from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.test import TransactionTestCase, override_settings

from apps.accounts.models import Role, StaffProfile, User
from apps.mikrotik.consumers import _authorized_tenant_id
from apps.tenants.models import Tenant, TenantMembership
from config.asgi import application


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class TenantUsageStreamTests(TransactionTestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Stream ISP',
            slug='stream-isp',
            primary_domain='stream-isp.logicisp.test',
        )
        self.other_tenant = Tenant.objects.create(
            name='Other Stream ISP',
            slug='other-stream-isp',
            primary_domain='other-stream-isp.logicisp.test',
        )
        role, _ = Role.objects.get_or_create(name=Role.RoleName.ADMIN)
        self.user = User.objects.create_user(
            username='stream-admin',
            password='test-password',
            is_staff_account=True,
        )
        StaffProfile.objects.create(user=self.user, role=role)
        TenantMembership.objects.create(tenant=self.tenant, user=self.user, role=role)
        self.client.force_login(self.user)
        self.session_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value

    def _communicator(self, host, origin=None):
        origin = origin or f'https://{host}'
        return WebsocketCommunicator(
            application,
            '/ws/usage/',
            headers=[
                (b'host', host.encode()),
                (b'origin', origin.encode()),
                (
                    b'cookie',
                    f'{settings.SESSION_COOKIE_NAME}={self.session_key}'.encode(),
                ),
            ],
        )

    def test_staff_receives_messages_only_from_their_tenant_group(self):
        self.assertEqual(
            async_to_sync(_authorized_tenant_id)(
                self.user,
                self.tenant.primary_domain,
            ),
            self.tenant.pk,
        )

        async def exercise():
            communicator = self._communicator(self.tenant.primary_domain)
            connected, response = await communicator.connect(timeout=2)
            self.assertTrue(connected, f'WebSocket connection was rejected: {response!r}')

            await get_channel_layer().group_send(
                f'tenant_usage_{self.tenant.pk}',
                {
                    'type': 'usage.session',
                    'data': {'id': 42, 'status': 'ACTIVE', 'upload_rate_bps': 800},
                },
            )
            message = await communicator.receive_json_from(timeout=2)
            await communicator.disconnect()
            return message

        message = async_to_sync(exercise)()
        self.assertEqual(
            message,
            {'id': 42, 'status': 'ACTIVE', 'upload_rate_bps': 800},
        )

    def test_staff_cannot_connect_to_another_tenant_or_cross_site_origin(self):
        async def connect(host, origin):
            communicator = self._communicator(host, origin)
            result = await communicator.connect(timeout=2)
            if result[0]:
                await communicator.disconnect()
            return result

        foreign_tenant = async_to_sync(connect)(
            self.other_tenant.primary_domain,
            f'https://{self.other_tenant.primary_domain}',
        )
        cross_site = async_to_sync(connect)(
            self.tenant.primary_domain,
            'https://attacker.example',
        )
        self.assertFalse(foreign_tenant[0])
        self.assertFalse(cross_site[0])
