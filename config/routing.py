from urllib.parse import urlsplit

from django.conf import settings
from django.http.request import validate_host
from django.urls import path

from apps.mikrotik.consumers import TenantUsageConsumer

websocket_urlpatterns = [
    path('ws/usage/', TenantUsageConsumer.as_asgi()),
]


class SameHostOriginValidator:
    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        headers = dict(scope.get('headers', ()))
        host_value = headers.get(b'host', b'').decode('ascii', errors='ignore')
        origin_value = headers.get(b'origin', b'').decode('ascii', errors='ignore')
        try:
            host = urlsplit(f'//{host_value}')
            origin = urlsplit(origin_value)
            host_port = host.port
            origin_port = origin.port
            valid = (
                bool(host.hostname)
                and validate_host(host.hostname, settings.ALLOWED_HOSTS)
                and host.username is None
                and host.password is None
                and not host.path
                and not host.query
                and not host.fragment
                and origin.scheme in ('http', 'https')
                and origin.hostname
                and origin.hostname.lower() == host.hostname.lower()
                and origin_port == host_port
                and not origin.username
                and not origin.password
                and not origin.path
                and not origin.query
                and not origin.fragment
            )
        except ValueError:
            valid = False

        if scope.get('type') == 'websocket' and not valid:
            await send({'type': 'websocket.close', 'code': 4403})
            return
        await self.application(scope, receive, send)
