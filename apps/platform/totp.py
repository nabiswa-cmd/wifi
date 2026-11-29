import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode


def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')


def current_totp_step(timestamp=None):
    timestamp = time.time() if timestamp is None else timestamp
    return int(timestamp // 30)


def totp_code(secret, step):
    padded = secret + ('=' * ((8 - len(secret) % 8) % 8))
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, struct.pack('>Q', step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f'{value % 1_000_000:06d}'


def verify_totp(secret, token, last_accepted_step=-1, timestamp=None):
    if not token or len(token) != 6 or not token.isdigit():
        return None
    current_step = current_totp_step(timestamp)
    for step in (current_step - 1, current_step, current_step + 1):
        if step > last_accepted_step and hmac.compare_digest(totp_code(secret, step), token):
            return step
    return None


def provisioning_uri(secret, username):
    label = quote(f'LOGICISP:{username}', safe=':')
    query = urlencode({
        'secret': secret,
        'issuer': 'LOGICISP',
        'algorithm': 'SHA1',
        'digits': 6,
        'period': 30,
    })
    return f'otpauth://totp/{label}?{query}'
