import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models


def _fernet():
    material = settings.PLATFORM_TOTP_ENCRYPTION_KEY.encode('utf-8')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


class EncryptedSecretField(models.TextField):
    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value in (None, ''):
            return value
        return _fernet().encrypt(value.encode('utf-8')).decode('ascii')

    def from_db_value(self, value, expression, connection):
        if value in (None, ''):
            return value
        try:
            return _fernet().decrypt(value.encode('ascii')).decode('utf-8')
        except InvalidToken as exc:
            raise ImproperlyConfigured(
                'Unable to decrypt platform authentication data. '
                'Verify PLATFORM_TOTP_ENCRYPTION_KEY is unchanged.'
            ) from exc

