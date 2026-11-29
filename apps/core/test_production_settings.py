from copy import deepcopy

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from config.security import validate_production_settings


class ProductionSettingsValidationTests(SimpleTestCase):
    def setUp(self):
        self.settings = {
            'DEBUG': False,
            'SECRET_KEY': 's' * 64,
            'DATABASE_URL': 'postgresql://logicisp:secret@localhost/logicisp',
            'REDIS_URL': 'redis://localhost:6379/0',
            'ALLOWED_HOSTS': ['isp.example.com', '.isp.example.com'],
            'CSRF_TRUSTED_ORIGINS': ['https://isp.example.com', 'https://*.isp.example.com'],
            'DARAJA_CREDENTIALS_KEY': 'd' * 64,
            'MIKROTIK_CREDENTIALS_KEY': 'm' * 64,
            'PLATFORM_TOTP_ENCRYPTION_KEY': 't' * 64,
            'PLATFORM_BASE_DOMAIN': 'isp.example.com',
            'PLATFORM_ADMIN_HOST': 'admin.isp.example.com',
            'SECURE_SSL_REDIRECT': True,
            'SECURE_HSTS_SECONDS': 31_536_000,
            'SECURE_HSTS_INCLUDE_SUBDOMAINS': True,
            'SESSION_COOKIE_SECURE': True,
            'CSRF_COOKIE_SECURE': True,
        }

    def test_accepts_complete_secure_production_settings(self):
        validate_production_settings(self.settings)

    def test_rejects_insecure_defaults_and_sqlite(self):
        invalid = deepcopy(self.settings)
        invalid['SECRET_KEY'] = 'insecure-dev-key-change-me'
        invalid['DATABASE_URL'] = ''
        invalid['MIKROTIK_CREDENTIALS_KEY'] = invalid['SECRET_KEY']

        with self.assertRaisesMessage(ImproperlyConfigured, 'Production configuration is incomplete'):
            validate_production_settings(invalid)

    def test_development_mode_does_not_require_production_secrets(self):
        validate_production_settings({'DEBUG': True})
