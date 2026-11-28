# VPS deployment

This guide targets an Ubuntu or Debian VPS with PostgreSQL, Nginx, Gunicorn,
and systemd. The main domain belongs to the platform's default `logic-isp`
tenant; each additional tenant uses `tenant-slug.example.com`.

## 1. DNS and network

Replace `example.com` and `203.0.113.10` with your domain and VPS IP:

- Add an `A` record for `@` pointing to the VPS.
- Add an `A` record for `*` pointing to the VPS.
- Add matching `AAAA` records only if the VPS has working public IPv6.
- Allow inbound TCP ports 80 and 443, and SSH from trusted addresses.
- Do not expose PostgreSQL (5432) or Gunicorn (8000) publicly.

Wildcard HTTPS certificates require a DNS-01 challenge. A normal HTTP
Let's Encrypt challenge does not issue certificates for `*.example.com`.
Use your DNS provider's Certbot plugin/API, or another trusted DNS-01
client. Include both `example.com` and `*.example.com` in the certificate.

## 2. Install services and create the database

Install Python, PostgreSQL, Nginx, and the PostgreSQL build dependencies:

```bash
sudo apt update
sudo apt install -y git python3-venv python3-dev build-essential libpq-dev \
  postgresql nginx
sudo -u postgres psql
```

In the PostgreSQL prompt, use a unique password:

```sql
CREATE USER logicisp WITH PASSWORD 'replace-with-a-long-unique-password';
CREATE DATABASE logicisp OWNER logicisp;
\q
```

Create a dedicated application account and install the code under
`/srv/logicisp`. Keep the project and virtual environment readable by the
service account; create writable media storage separately:

```bash
sudo adduser --system --group --home /srv/logicisp logicisp
sudo install -d -o logicisp -g logicisp /srv/logicisp/media
```

Clone or copy this repository to `/srv/logicisp`, then install dependencies:

```bash
cd /srv/logicisp
sudo -u logicisp python3 -m venv venv
sudo -u logicisp venv/bin/pip install -r requirements.txt
```

## 3. Configure the application

Create the restricted environment file and open it for editing:

```bash
sudo install -d -o root -g logicisp -m 0750 /etc/logicisp
sudo install -o root -g logicisp -m 0640 /dev/null /etc/logicisp/logicisp.env
sudoedit /etc/logicisp/logicisp.env
```

Set its values as below. Never commit this file or put real secrets in the
repository:

```dotenv
DJANGO_SECRET_KEY=generate-a-long-random-secret
DARAJA_CREDENTIALS_KEY=generate-a-different-long-random-secret
MIKROTIK_CREDENTIALS_KEY=generate-another-long-random-secret
DJANGO_DEBUG=False
PLATFORM_BASE_DOMAIN=example.com
PLATFORM_DEFAULT_TENANT_SLUG=logic-isp
ALLOWED_HOSTS=example.com,.example.com
CSRF_TRUSTED_ORIGINS=https://example.com,https://*.example.com
DATABASE_URL=postgres://logicisp:URL_ENCODED_PASSWORD@127.0.0.1:5432/logicisp
DATABASE_SSL_REQUIRE=False
SECURE_SSL_REDIRECT=True
DEFAULT_TIMEZONE=Africa/Nairobi
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=your-mailbox@gmail.com
EMAIL_HOST_PASSWORD=use-a-gmail-app-password
DEFAULT_FROM_EMAIL=LOGIC ISP <your-mailbox@gmail.com>
GOOGLE_OAUTH_CLIENT_ID=your-google-oauth-client-id
GOOGLE_OAUTH_CLIENT_SECRET=your-google-oauth-client-secret
```

Generate secret values with
`python -c "import secrets; print(secrets.token_urlsafe(50))"`. URL-encode
reserved characters in the PostgreSQL password. Keep
`DJANGO_SECRET_KEY`, `DARAJA_CREDENTIALS_KEY`, and
`MIKROTIK_CREDENTIALS_KEY` stable across releases. Changing the Daraja key
prevents the application from decrypting saved tenant credentials; changing
the MikroTik key affects derived PPPoE subscriber passwords.

The current customer STK flow continues to use the shared platform Daraja
account. Configure its `MPESA_ENV`, `MPESA_CONSUMER_KEY`,
`MPESA_CONSUMER_SECRET`, `MPESA_SHORTCODE`, `MPESA_TILL_NUMBER`,
`MPESA_PASSKEY`, and `MPESA_ACCOUNT_TYPE` values here. Per-tenant Daraja
credentials can be saved by a platform superuser, but are staged for later
use. Tenant payout destinations are encrypted and used for manual settlement;
automated B2C payouts are not enabled.

Apply migrations, collect static files, and create the platform superuser.
The service account can read the restricted environment file through its
group membership; load it in each command's shell:

```bash
cd /srv/logicisp
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py migrate'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py collectstatic --noinput'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py createsuperuser'
```

The initial `logic-isp` tenant is created by the tenant migration. Log into
`https://example.com/django-admin/` using the superuser for platform
administration. ISP owners can register at `https://example.com/signup/` with
email verification or Google. A verified signup creates a trial tenant and its
initial Admin membership, then opens that tenant's
`https://tenant-slug.example.com/admin-portal/` dashboard. Google OAuth uses
the exact callback URL `https://example.com/signup/google/callback/`; register
it in the Google OAuth client. The email SMTP settings above are required for
OTP and welcome emails. Keep the session cookie domain on the platform's
wildcard subdomains (the default follows `PLATFORM_BASE_DOMAIN`).

For Gmail SMTP, use a Google App Password (not the account's normal password)
and set `DEFAULT_FROM_EMAIL` to an address permitted by that mailbox. Configure
the Google OAuth web client with the callback URL above and keep its client
secret only in the restricted VPS environment file.

The customer and staff portals resolve tenants by hostname. Each tenant uses
the same application but receives a different subdomain and tenant-scoped
records. The Nginx wildcard host and wildcard TLS certificate are required
for these tenant portals.

With `PLATFORM_BASE_DOMAIN` configured, STK requests send their callback to
the same tenant hostname that initiated payment, so the callback is resolved
inside that tenant's data scope.

## 4. Install systemd services

Copy the included unit files and enable the web and background worker:

```bash
sudo cp deploy/logicisp-web.service /etc/systemd/system/
sudo cp deploy/logicisp-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now logicisp-web logicisp-worker
sudo systemctl status logicisp-web logicisp-worker
```

The web unit binds Gunicorn only to `127.0.0.1:8000`. The worker runs
subscription expiry and MikroTik synchronization commands independently of
web requests. Inspect logs with:

```bash
sudo journalctl -u logicisp-web -u logicisp-worker -f
```

## 5. Configure Nginx and TLS

Copy `deploy/nginx-logicisp.conf` to `/etc/nginx/sites-available/logicisp`,
replace `example.com` and the certificate paths, enable the site, and check
the configuration:

```bash
sudo ln -s /etc/nginx/sites-available/logicisp /etc/nginx/sites-enabled/logicisp
# On a fresh Nginx install, disable its packaged default site if present.
if [ -L /etc/nginx/sites-enabled/default ]; then
  sudo unlink /etc/nginx/sites-enabled/default
fi
sudo nginx -t
sudo systemctl reload nginx
```

The sample Nginx configuration redirects HTTP to HTTPS, passes the original
host and HTTPS scheme to Django, and serves `/static/` and `/media/` from
their persistent VPS directories. Keep the Nginx `server_name` wildcard and
the TLS certificate's wildcard name aligned with `PLATFORM_BASE_DOMAIN`.
Unknown HTTP/HTTPS hostnames are closed at Nginx rather than being redirected
or proxied to the application.

After both services and Nginx are running, verify the site and tenant routing.
Replace `new-isp` with a tenant slug you created in Django Admin:

```bash
curl --fail --silent --show-error -o /dev/null -w '%{http_code}\n' https://example.com/
curl --fail --silent --show-error -o /dev/null -w '%{http_code}\n' https://new-isp.example.com/
sudo systemctl is-active logicisp-web logicisp-worker nginx postgresql
```

## 6. Backups and operations

- Back up PostgreSQL and `/srv/logicisp/media` off the VPS, and test restores.
- Keep the OS, Python dependencies, Nginx, and PostgreSQL updated.
- Review logs and configure monitoring for both systemd services.
- Restrict admin access and SSH; use strong, unique passwords and MFA where
  available.
- Do not expose the MikroTik API to the public internet. Install the
  on-site agent near the router using [agent/README.md](agent/README.md).

This deployment configures the web app and tenant routing. DNS, certificate
issuance, and live router connectivity cannot be verified until the domain
and VPS exist. M-Pesa credentials/callbacks and router agent credentials
must be configured separately before testing those integrations.
