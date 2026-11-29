from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from apps.tenants.hosts import resolve_tenant_host
from apps.tenants.roles import staff_role_name


@database_sync_to_async
def _authorized_tenant_id(user, host):
    tenant = resolve_tenant_host(host)
    if tenant is None or staff_role_name(user, tenant) is None:
        return None
    return tenant.pk


class TenantUsageConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        headers = dict(self.scope.get('headers', ()))
        host = headers.get(b'host', b'').decode('ascii', errors='ignore')
        tenant_id = await _authorized_tenant_id(self.scope.get('user'), host)
        if tenant_id is None:
            await self.close(code=4403)
            return

        self.usage_group = f'tenant_usage_{tenant_id}'
        await self.channel_layer.group_add(self.usage_group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        usage_group = getattr(self, 'usage_group', None)
        if usage_group:
            await self.channel_layer.group_discard(usage_group, self.channel_name)

    async def usage_session(self, event):
        await self.send_json(event['data'])

    async def receive_json(self, content, **kwargs):
        await self.close(code=1008)
