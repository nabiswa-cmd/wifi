from types import SimpleNamespace

from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.core.rate_limits import is_rate_limited


@override_settings(CACHES={
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'rate-limit-tests',
    },
})
class SharedRateLimitTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def _request(self, ip, tenant_id):
        request = self.factory.post('/', REMOTE_ADDR=ip)
        request.tenant = SimpleNamespace(pk=tenant_id)
        return request

    def test_limit_is_shared_per_tenant_ip_and_subject(self):
        request = self._request('192.0.2.10', 17)
        self.assertFalse(is_rate_limited(request, 'login', 2, 60, subject='owner'))
        self.assertFalse(is_rate_limited(request, 'login', 2, 60, subject='owner'))
        self.assertTrue(is_rate_limited(request, 'login', 2, 60, subject='owner'))

        self.assertFalse(
            is_rate_limited(
                self._request('192.0.2.11', 17),
                'login',
                2,
                60,
                subject='owner',
            ),
        )
        self.assertFalse(
            is_rate_limited(
                self._request('192.0.2.10', 18),
                'login',
                2,
                60,
                subject='owner',
            ),
        )
