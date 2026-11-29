import hashlib
import ipaddress

from django.core.cache import cache
from django.http import JsonResponse


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_REAL_IP', '').strip()
    remote = request.META.get('REMOTE_ADDR', '').strip()
    for candidate in (forwarded, remote):
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            continue
    return 'unknown'


def is_rate_limited(request, bucket, limit, window_seconds, subject=''):
    tenant_id = getattr(getattr(request, 'tenant', None), 'pk', 'global')
    identity = f'{tenant_id}:{bucket}:{_client_ip(request)}:{subject}'
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    key = f'logicisp:rate-limit:{bucket}:{digest}'
    if cache.add(key, 1, timeout=window_seconds):
        return False
    try:
        count = cache.incr(key)
    except ValueError:
        cache.add(key, 1, timeout=window_seconds)
        return False
    return count > limit


def rate_limited_json(message, retry_after):
    response = JsonResponse({'error': message}, status=429)
    response['Retry-After'] = str(retry_after)
    return response
