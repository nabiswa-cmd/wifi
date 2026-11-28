import hashlib
import hmac
import secrets

from django.conf import settings


def new_access_token():
    return secrets.token_urlsafe(32)


def access_token_hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def token_matches(token, token_hash):
    return bool(token and token_hash) and hmac.compare_digest(access_token_hash(token), token_hash)


def pppoe_credentials(subscription):
    identity = f'{subscription.tenant_id}:{subscription.pk}'.encode('utf-8')
    key = settings.MIKROTIK_CREDENTIALS_KEY.encode('utf-8')
    password = hmac.new(key, b'logic-isp-pppoe:' + identity, hashlib.sha256).hexdigest()[:32]
    username = f'isp-{subscription.tenant_id}-{subscription.pk}'
    return username, password
