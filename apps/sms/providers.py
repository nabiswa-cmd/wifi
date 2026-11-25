"""
SMS provider adapter. Africa's Talking is the supported provider.

Request shape (form-encoded POST to /version1/messaging, `apiKey` header, fields
username/to/message/from) and the response shape (SMSMessageData.Recipients with
statusCode/number/status/cost/messageId) follow Africa's Talking's published API.
It has NOT been exercised against a live account from this codebase: test with
the sandbox (AT_ENV=sandbox) before sending to real customers.
"""
import logging
from dataclasses import dataclass

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

HOSTS = {
    'sandbox': 'https://api.sandbox.africastalking.com',
    'production': 'https://api.africastalking.com',
}
# Africa's Talking per-recipient codes: 100 processed, 101 sent, 102 queued.
ACCEPTED_CODES = {100, 101, 102}


class SmsProviderError(Exception):
    """The provider could not be reached or rejected the whole request."""


@dataclass
class RecipientResult:
    phone_number: str
    accepted: bool
    status: str
    message_id: str = ''
    cost: str = ''


def is_configured():
    return bool(
        getattr(settings, 'SMS_PROVIDER', '') == 'africastalking'
        and getattr(settings, 'AT_USERNAME', '')
        and getattr(settings, 'AT_API_KEY', '')
    )


def send_batch(phone_numbers, text):
    """Send one text to up to ~100 numbers (E.164, e.g. +2547...). Returns RecipientResult list."""
    if not is_configured():
        raise SmsProviderError('The SMS provider is not configured.')
    env = getattr(settings, 'AT_ENV', 'production')
    url = f'{HOSTS.get(env, HOSTS["production"])}/version1/messaging'
    data = {
        'username': settings.AT_USERNAME,
        'to': ','.join(phone_numbers),
        'message': text,
    }
    sender = getattr(settings, 'AT_SENDER_ID', '')
    if sender:
        data['from'] = sender
    try:
        response = requests.post(
            url,
            data=data,
            headers={'apiKey': settings.AT_API_KEY, 'Accept': 'application/json'},
            timeout=20,
        )
    except requests.RequestException as exc:
        raise SmsProviderError(f'Could not reach the SMS provider: {exc.__class__.__name__}') from exc
    if response.status_code not in (200, 201):
        raise SmsProviderError(f'The SMS provider rejected the request (HTTP {response.status_code}).')
    try:
        recipients = response.json()['SMSMessageData']['Recipients']
    except (ValueError, KeyError, TypeError) as exc:
        raise SmsProviderError('The SMS provider returned an unreadable response.') from exc

    results = []
    for item in recipients:
        try:
            code = int(item.get('statusCode'))
        except (TypeError, ValueError):
            code = -1
        results.append(RecipientResult(
            phone_number=str(item.get('number', '')),
            accepted=code in ACCEPTED_CODES,
            status=str(item.get('status', ''))[:60],
            message_id=str(item.get('messageId', ''))[:100],
            cost=str(item.get('cost', ''))[:30],
        ))
    return results
