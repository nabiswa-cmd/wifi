"""
Django settings for the NABISWA WIFI billing platform.

Design notes:
- PostgreSQL is used in deployment through DATABASE_URL; SQLite is a local fallback.
- Media is stored on the VPS filesystem and must be included in backups.
- Everything sensitive comes from environment variables (python-decouple).
"""
import os
from pathlib import Path
from decouple import config, Csv
import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config('DJANGO_SECRET_KEY', default='insecure-dev-key-change-me')
DEBUG = config('DJANGO_DEBUG', default=False, cast=bool)
PLATFORM_BASE_DOMAIN = config('PLATFORM_BASE_DOMAIN', default='').strip().lower().strip('.')
PLATFORM_DEFAULT_TENANT_SLUG = config('PLATFORM_DEFAULT_TENANT_SLUG', default='logic-isp')
PLATFORM_ADMIN_HOST = config(
    'PLATFORM_ADMIN_HOST',
    default=f'admin.{PLATFORM_BASE_DOMAIN}' if PLATFORM_BASE_DOMAIN else '',
).strip().lower().strip('.')
PLATFORM_TOTP_ENCRYPTION_KEY = config('PLATFORM_TOTP_ENCRYPTION_KEY', default=SECRET_KEY)

default_hosts = ['localhost', '127.0.0.1', 'testserver']
default_csrf_origins = []
if PLATFORM_BASE_DOMAIN:
    default_hosts.extend([PLATFORM_BASE_DOMAIN, f'.{PLATFORM_BASE_DOMAIN}'])
    default_csrf_origins.extend([
        f'https://{PLATFORM_BASE_DOMAIN}',
        f'https://*.{PLATFORM_BASE_DOMAIN}',
    ])
ALLOWED_HOSTS = config('ALLOWED_HOSTS', default=','.join(default_hosts), cast=Csv())
CSRF_TRUSTED_ORIGINS = config(
    'CSRF_TRUSTED_ORIGINS',
    default=','.join(default_csrf_origins),
    cast=Csv(),
)

INSTALLED_APPS = [
    'daphne',
    'channels',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'rest_framework',
    'corsheaders',

    # Project apps
    'apps.core',
    'apps.platform',
    'apps.tenants',
    'apps.accounts',
    'apps.customers',
    'apps.packages',
    'apps.billing',
    'apps.mikrotik',
    'apps.vouchers',
    'apps.loyalty',
    'apps.sms',
]

AUTH_USER_MODEL = 'accounts.User'

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'apps.platform.middleware.PlatformHostMiddleware',
    'apps.tenants.middleware.TenantResolutionMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'apps.core.middleware.IdleSessionTimeoutMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'apps.core.middleware.AuditRequestMiddleware',
]

# Shareholders/staff are auto-logged-out after this many seconds of
# inactivity (see apps.core.middleware.IdleSessionTimeoutMiddleware).
# Customer/captive-portal sessions are unaffected.
SHAREHOLDER_IDLE_TIMEOUT_SECONDS = 3600

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.core.context_processors.branding',
                'apps.core.context_processors.feedback_badge',
                'apps.core.context_processors.admin_action_badges',
                'apps.core.context_processors.tenant_shareholder',
                'apps.core.context_processors.tenant_features',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

REDIS_URL = config('REDIS_URL', default='')
if REDIS_URL:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [REDIS_URL]},
        },
    }
else:
    CHANNEL_LAYERS = {
        'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
    }
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
            'KEY_PREFIX': 'logicisp:cache',
        },
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'logicisp-local',
        },
    }

# PostgreSQL is selected by DATABASE_URL in deployment; SQLite remains a
# convenient local-development fallback.
DATABASE_URL = config('DATABASE_URL', default='')
if DATABASE_URL:
    DATABASES = {
        'default': dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=config('DATABASE_CONN_MAX_AGE', default=600, cast=int),
            ssl_require=config('DATABASE_SSL_REQUIRE', default=False, cast=bool),
        ),
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        },
    }
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = config('DEFAULT_TIMEZONE', default='Africa/Nairobi')
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
        'rest_framework.authentication.TokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'apps.platform.permissions.FeatureFlagPermission',
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.ScopedRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'mpesa-stkpush': '10/min',
        'mpesa-callback': '60/min',
    },
}

CORS_ALLOWED_ORIGINS = config('CORS_ALLOWED_ORIGINS', default='', cast=Csv())

# --- M-Pesa Daraja (never referenced from templates/JS) ---
MPESA_ENV = config('MPESA_ENV', default='sandbox')
MPESA_CONSUMER_KEY = config('MPESA_CONSUMER_KEY', default='')
MPESA_CONSUMER_SECRET = config('MPESA_CONSUMER_SECRET', default='')

# These are NOT the same number for a Buy Goods Till:
#   MPESA_SHORTCODE   -> BusinessShortCode: the HO/store number registered
#                        on Daraja (what the API authenticates against).
#   MPESA_TILL_NUMBER -> PartyB: the actual till number customers dial/select
#                        via SIM Toolkit or M-PESA app to pay. For a Paybill
#                        account these are usually the same number, so
#                        MPESA_TILL_NUMBER can be left blank and PartyB
#                        falls back to MPESA_SHORTCODE (see below).
MPESA_SHORTCODE = config('MPESA_SHORTCODE', default='')
MPESA_TILL_NUMBER = config('MPESA_TILL_NUMBER', default='')
MPESA_PASSKEY = config('MPESA_PASSKEY', default='')
MPESA_CALLBACK_URL = config('MPESA_CALLBACK_URL', default='')

# The shared platform Daraja account can be configured for a Till (Buy
# Goods) or Paybill; this decides the STK push "TransactionType":
#   TILL    -> CustomerBuyGoodsOnline  (PartyB = MPESA_TILL_NUMBER)
#   PAYBILL -> CustomerPayBillOnline   (PartyB = MPESA_SHORTCODE)
MPESA_ACCOUNT_TYPE = config('MPESA_ACCOUNT_TYPE', default='TILL')  # 'TILL' or 'PAYBILL'
MPESA_TRANSACTION_TYPE = (
    'CustomerBuyGoodsOnline' if MPESA_ACCOUNT_TYPE == 'TILL' else 'CustomerPayBillOnline'
)
# Resolve the actual PartyB once so the STK request builder can use it.
MPESA_PARTY_B = MPESA_TILL_NUMBER if MPESA_ACCOUNT_TYPE == 'TILL' and MPESA_TILL_NUMBER else MPESA_SHORTCODE

# --- Outgoing email (Gmail SMTP) ---
# Shareholder-facing emails (welcome, withdrawal approved, voucher approved,
# share-increase approved) plus the admin's own "new withdrawal request"
# notification all go out through this one backend. Point it at a Gmail
# account: EMAIL_HOST_USER is the Gmail address, EMAIL_HOST_PASSWORD is a
# 16-character Gmail "App Password" (Google Account -> Security -> App
# passwords), not the normal login password  Gmail rejects SMTP AUTH with
# the account password directly. If these are left blank, Django falls back
# to printing emails to the console instead of failing the request that
# triggered them (see apps.core.emails, every send_* there is wrapped so a
# broken mail server never blocks an approval/withdrawal/voucher action).
EMAIL_BACKEND = config(
    'EMAIL_BACKEND',
    default='django.core.mail.backends.smtp.EmailBackend' if config('EMAIL_HOST_USER', default='')
    else 'django.core.mail.backends.console.EmailBackend',
)
EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default=EMAIL_HOST_USER or 'no-reply@example.com')

# --- Tenant owner signup and Google OAuth ---
GOOGLE_OAUTH_CLIENT_ID = config('GOOGLE_OAUTH_CLIENT_ID', default='')
GOOGLE_OAUTH_CLIENT_SECRET = config('GOOGLE_OAUTH_CLIENT_SECRET', default='')

# Every new withdrawal request also emails this address so the Company
# hears about it immediately, even away from the portal. Overridable via
# env; defaults to the address given for this project.
ADMIN_NOTIFICATION_EMAIL = config('ADMIN_NOTIFICATION_EMAIL', default='nabiswaj8@gmail.com')

# --- Internal worker auth (for the separate expiry/MikroTik-sync process) ---
INTERNAL_TASK_TOKEN = config('INTERNAL_TASK_TOKEN', default='')

# --- On-site MikroTik agent auth (Bearer token the agent sends on every
# request to /api/mikrotik/jobs/..., /complete/, and /heartbeat/). Must
# match the same value in the agent's .env (MIKROTIK_AGENT_API_KEY). ---
MIKROTIK_AGENT_API_KEY = config('MIKROTIK_AGENT_API_KEY', default='')
MIKROTIK_CREDENTIALS_KEY = config('MIKROTIK_CREDENTIALS_KEY', default=SECRET_KEY)
DARAJA_CREDENTIALS_KEY = config('DARAJA_CREDENTIALS_KEY', default=SECRET_KEY)

# Router-initiated private connectivity for the central RADIUS service.
MIKROTIK_RADIUS_API_TOKEN = config('MIKROTIK_RADIUS_API_TOKEN', default='')
MIKROTIK_RADIUS_SERVER_IP = config('MIKROTIK_RADIUS_SERVER_IP', default='')
MIKROTIK_VPN_ENDPOINT = config('MIKROTIK_VPN_ENDPOINT', default='')
MIKROTIK_VPN_SUBNET = config('MIKROTIK_VPN_SUBNET', default='10.77.0.0/16')
MIKROTIK_WIREGUARD_PUBLIC_KEY = config('MIKROTIK_WIREGUARD_PUBLIC_KEY', default='')
MIKROTIK_WIREGUARD_PORT = config('MIKROTIK_WIREGUARD_PORT', default=51820, cast=int)
MIKROTIK_V6_IPSEC_SECRET = config('MIKROTIK_V6_IPSEC_SECRET', default='')

LOGIN_URL = '/admin-portal/login/'
SESSION_COOKIE_DOMAIN = config(
    'SESSION_COOKIE_DOMAIN',
    default=f'.{PLATFORM_BASE_DOMAIN}' if PLATFORM_BASE_DOMAIN else '',
) or None
CSRF_COOKIE_DOMAIN = config(
    'CSRF_COOKIE_DOMAIN',
    default=SESSION_COOKIE_DOMAIN or '',
) or None
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
# Nginx terminates HTTPS and forwards this header to the local Gunicorn app.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_SSL_REDIRECT = config('SECURE_SSL_REDIRECT', default=not DEBUG, cast=bool)
SECURE_HSTS_SECONDS = config(
    'SECURE_HSTS_SECONDS',
    default=0 if DEBUG else 31_536_000,
    cast=int,
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = config(
    'SECURE_HSTS_INCLUDE_SUBDOMAINS',
    default=not DEBUG,
    cast=bool,
)
SECURE_HSTS_PRELOAD = config('SECURE_HSTS_PRELOAD', default=False, cast=bool)
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'

if not DEBUG:
    from config.security import validate_production_settings

    validate_production_settings({
        'DEBUG': DEBUG,
        'SECRET_KEY': SECRET_KEY,
        'DATABASE_URL': DATABASE_URL,
        'ALLOWED_HOSTS': ALLOWED_HOSTS,
        'CSRF_TRUSTED_ORIGINS': CSRF_TRUSTED_ORIGINS,
        'DARAJA_CREDENTIALS_KEY': DARAJA_CREDENTIALS_KEY,
        'MIKROTIK_CREDENTIALS_KEY': MIKROTIK_CREDENTIALS_KEY,
        'PLATFORM_TOTP_ENCRYPTION_KEY': PLATFORM_TOTP_ENCRYPTION_KEY,
        'PLATFORM_BASE_DOMAIN': PLATFORM_BASE_DOMAIN,
        'PLATFORM_ADMIN_HOST': PLATFORM_ADMIN_HOST,
        'SECURE_SSL_REDIRECT': SECURE_SSL_REDIRECT,
        'SECURE_HSTS_SECONDS': SECURE_HSTS_SECONDS,
        'SECURE_HSTS_INCLUDE_SUBDOMAINS': SECURE_HSTS_INCLUDE_SUBDOMAINS,
        'SESSION_COOKIE_SECURE': SESSION_COOKIE_SECURE,
        'CSRF_COOKIE_SECURE': CSRF_COOKIE_SECURE,
        'REDIS_URL': REDIS_URL,
    })


# --- Tenant SMS (Africa's Talking). One platform-wide account; tenants send to their own customers. ---
# Leave AT_* blank to switch SMS off: the SMS page then says it is not set up and nothing is sent.
SMS_PROVIDER = config('SMS_PROVIDER', default='africastalking')
AT_USERNAME = config('AT_USERNAME', default='')
AT_API_KEY = config('AT_API_KEY', default='')
AT_SENDER_ID = config('AT_SENDER_ID', default='')
AT_ENV = config('AT_ENV', default='sandbox')   # use 'production' only after sandbox testing
SMS_DAILY_LIMIT_PER_TENANT = config('SMS_DAILY_LIMIT_PER_TENANT', default=2000, cast=int)
SMS_MAX_RECIPIENTS_PER_MESSAGE = config('SMS_MAX_RECIPIENTS_PER_MESSAGE', default=1000, cast=int)

# When a tenant is suspended its customer portal is switched off (no purchases, no renewals),
# but customers who already paid keep service until their own package expires.
# Set to False to cut every customer off immediately instead.
SUSPENDED_TENANTS_HONOUR_PAID_ACCESS = config('SUSPENDED_TENANTS_HONOUR_PAID_ACCESS', default=True, cast=bool)
