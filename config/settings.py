"""
Django settings for the NABISWA WIFI billing platform.

Design notes:
- No SQLite, ever. DATABASE_URL always points at Supabase Postgres.
- No reliance on local filesystem for persistent data (media should move to
  Supabase Storage / S3-compatible storage once needed; not required for Phase 1).
- Everything sensitive comes from environment variables (python-decouple).
"""
import os
from pathlib import Path
from decouple import config, Csv
import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config('DJANGO_SECRET_KEY', default='insecure-dev-key-change-me')
DEBUG = config('DJANGO_DEBUG', default=False, cast=bool)
# Railway assigns you a *.up.railway.app domain (and your own domain if you
# attach one)   put the actual hostname(s) in the ALLOWED_HOSTS env var,
# comma-separated, once you know them. '*' is a safe default to get you
# deployed first, but tighten it once the real domain is live.
ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='*', cast=Csv())
# Django 4+ requires the *scheme* here too, e.g.
# CSRF_TRUSTED_ORIGINS=https://your-app.up.railway.app
CSRF_TRUSTED_ORIGINS = config('CSRF_TRUSTED_ORIGINS', default='', cast=Csv())

INSTALLED_APPS = [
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
    'apps.accounts',
    'apps.customers',
    'apps.packages',
    'apps.billing',
    'apps.mikrotik',
    'apps.vouchers',
    'apps.loyalty',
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
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# --- Database: Supabase Postgres only, never SQLite ---
# DATABASES = {
#     'default': dj_database_url.config(
#         default=config('DATABASE_URL'),
#         conn_max_age=0,          # serverless: don't hold connections open between invocations
#         ssl_require=True,
#     )
# }
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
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

# NABISWA WIFI takes payments on a Till (Buy Goods), not a Paybill  this
# decides the STK push "TransactionType" in Phase 3:
#   TILL    -> CustomerBuyGoodsOnline  (PartyB = MPESA_TILL_NUMBER)
#   PAYBILL -> CustomerPayBillOnline   (PartyB = MPESA_SHORTCODE)
MPESA_ACCOUNT_TYPE = config('MPESA_ACCOUNT_TYPE', default='TILL')  # 'TILL' or 'PAYBILL'
MPESA_TRANSACTION_TYPE = (
    'CustomerBuyGoodsOnline' if MPESA_ACCOUNT_TYPE == 'TILL' else 'CustomerPayBillOnline'
)
# The actual PartyB to send in the STK push payload  resolved once here
# so Phase 3's request-building code just reads settings.MPESA_PARTY_B.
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

LOGIN_URL = '/admin-portal/login/'
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
# Railway (like most PaaS) terminates HTTPS at its edge and forwards your
# app plain HTTP internally. Without this, Django doesn't know the
# original request was secure, which silently breaks CSRF validation on
# POST requests (they 403) even though the browser genuinely used HTTPS.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = 'DENY'
