from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured


def validate_production_settings(values):
    if values['DEBUG']:
        return

    errors = []
    secret_key = values['SECRET_KEY']
    if len(secret_key) < 50 or secret_key == 'insecure-dev-key-change-me':
        errors.append('DJANGO_SECRET_KEY must be at least 50 characters and non-default')

    database_url = values['DATABASE_URL']
    if not database_url or urlsplit(database_url).scheme not in ('postgres', 'postgresql'):
        errors.append('DATABASE_URL must point to PostgreSQL')

    redis_url = urlsplit(values.get('REDIS_URL', ''))
    if redis_url.scheme not in ('redis', 'rediss') or not redis_url.netloc:
        errors.append('REDIS_URL must point to a configured Redis service')

    hosts = values['ALLOWED_HOSTS']
    if not hosts or '*' in hosts:
        errors.append('ALLOWED_HOSTS must contain explicit production hosts')

    csrf_origins = values['CSRF_TRUSTED_ORIGINS']
    if not csrf_origins or any(not origin.startswith('https://') for origin in csrf_origins):
        errors.append('CSRF_TRUSTED_ORIGINS must contain HTTPS origins')

    for setting_name in (
        'DARAJA_CREDENTIALS_KEY',
        'MIKROTIK_CREDENTIALS_KEY',
        'PLATFORM_TOTP_ENCRYPTION_KEY',
    ):
        key = values[setting_name]
        if len(key) < 32 or key == secret_key:
            errors.append(f'{setting_name} must be a separate key of at least 32 characters')

    if not values['PLATFORM_BASE_DOMAIN'] or not values['PLATFORM_ADMIN_HOST']:
        errors.append('PLATFORM_BASE_DOMAIN and PLATFORM_ADMIN_HOST are required')

    if not values['SECURE_SSL_REDIRECT']:
        errors.append('SECURE_SSL_REDIRECT must be enabled')
    if values.get('SECURE_HSTS_SECONDS', 0) < 31_536_000:
        errors.append('SECURE_HSTS_SECONDS must be at least one year')
    if not values.get('SECURE_HSTS_INCLUDE_SUBDOMAINS', False):
        errors.append('SECURE_HSTS_INCLUDE_SUBDOMAINS must be enabled')
    if not values['SESSION_COOKIE_SECURE'] or not values['CSRF_COOKIE_SECURE']:
        errors.append('Secure session and CSRF cookies must be enabled')

    if errors:
        raise ImproperlyConfigured(
            'Production configuration is incomplete: ' + '; '.join(errors),
        )
