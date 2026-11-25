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

The supplied tenant routing and Nginx configuration support the platform
domain and its wildcard subdomains only. A tenant's custom domain is not
self-service: adding a database domain alone is insufficient. It also needs
DNS pointing to this VPS, a certificate covering that hostname, matching
Nginx `server_name`, and updates to Django `ALLOWED_HOSTS` and
`CSRF_TRUSTED_ORIGINS`. Do not advertise custom-domain onboarding until that
operator-managed workflow is configured and tested.

Self-service Spaceship DNS verification and TLS provisioning are not
implemented yet. Do not enter a DNS API token into the application until the
provider integration is available and reviewed.

## 2. Install services and create the database

Install Python, PostgreSQL, Nginx, and the PostgreSQL build dependencies:

```bash
sudo apt update
sudo apt install -y git python3-venv python3-dev build-essential libpq-dev \
  postgresql redis-server nginx
sudo systemctl enable --now redis-server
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
MIKROTIK_RADIUS_API_TOKEN=generate-a-separate-long-random-token
MIKROTIK_RADIUS_SERVER_IP=10.77.0.1
MIKROTIK_VPN_ENDPOINT=vpn.example.com
MIKROTIK_VPN_SUBNET=10.77.0.0/16
MIKROTIK_WIREGUARD_PUBLIC_KEY=base64-server-wireguard-public-key
MIKROTIK_WIREGUARD_PORT=51820
DJANGO_DEBUG=False
PLATFORM_BASE_DOMAIN=example.com
PLATFORM_DEFAULT_TENANT_SLUG=logic-isp
PLATFORM_ADMIN_HOST=admin.example.com
PLATFORM_TOTP_ENCRYPTION_KEY=generate-a-stable-random-encryption-secret
ALLOWED_HOSTS=example.com,.example.com
CSRF_TRUSTED_ORIGINS=https://example.com,https://*.example.com
DATABASE_URL=postgres://logicisp:URL_ENCODED_PASSWORD@127.0.0.1:5432/logicisp
DATABASE_SSL_REQUIRE=False
SECURE_SSL_REDIRECT=True
SECURE_HSTS_SECONDS=31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS=True
REDIS_URL=redis://127.0.0.1:6379/0
DEFAULT_TIMEZONE=Africa/Nairobi
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=your-mailbox@gmail.com
EMAIL_HOST_PASSWORD=use-a-gmail-app-password
DEFAULT_FROM_EMAIL="LOGIC ISP <your-mailbox@gmail.com>"
GOOGLE_OAUTH_CLIENT_ID=your-google-oauth-client-id
GOOGLE_OAUTH_CLIENT_SECRET=your-google-oauth-client-secret
```

Generate secret values with
`python -c "import secrets; print(secrets.token_urlsafe(50))"`. URL-encode
reserved characters in the PostgreSQL password. Keep
`DJANGO_SECRET_KEY`, `DARAJA_CREDENTIALS_KEY`, and
`MIKROTIK_CREDENTIALS_KEY` stable across releases. Also keep
`PLATFORM_TOTP_ENCRYPTION_KEY` stable after platform staff enroll. Changing
the Daraja key
prevents the application from decrypting saved tenant credentials; changing
the MikroTik key affects derived PPPoE subscriber passwords. Changing the
platform TOTP key prevents staff from verifying their enrolled authenticator.
When `DJANGO_DEBUG=False`, Django startup now rejects the development secret,
SQLite/missing database URL, wildcard/empty hosts, missing HTTPS CSRF origins,
reused encryption keys, and disabled HTTPS/cookie protections.
Redis is required for cross-process live usage updates and throttling. Keep it
bound to localhost or a private network; do not expose port 6379 publicly.
Production also requires HSTS for one year and its subdomains.

The current customer STK flow continues to collect into the shared
LogicISPWallet Daraja account. Configure its `MPESA_ENV`, `MPESA_CONSUMER_KEY`,
`MPESA_CONSUMER_SECRET`, `MPESA_SHORTCODE`, `MPESA_TILL_NUMBER`,
`MPESA_PASSKEY`, and `MPESA_ACCOUNT_TYPE` values here. Per-tenant Daraja
credentials can be saved encrypted by a platform superuser, but remain
inactive while collections use LogicISPWallet. The platform commission
defaults to 5% and can be changed per tenant by the platform superuser; the
rate and amount are snapshotted for each successful payment. Tenant owners
save an encrypted M-Pesa or bank destination. The platform admin records a
manual transfer against the tenant's available balance after sending it;
automated B2C payouts are not enabled.

### Agent-free central RADIUS on Ubuntu (RouterOS 7 recommended)

The app does not install or manage the VPS VPN or FreeRADIUS services. Complete
These steps before selecting **Central RADIUS** in a tenant portal. They cover
the RouterOS 7 WireGuard path. RouterOS 6 uses the on-site agent, which
connects locally and does not require a separate L2TP/IPsec server.

#### 1. DNS, packages, and firewall

Create a DNS `A` record such as `vpn.example.com` pointing to the VPS public
IPv4 address. Use that hostname for `MIKROTIK_VPN_ENDPOINT`; it must resolve
from the router and contain no URL scheme or port. In the VPS provider's
firewall, allow inbound TCP 22 (or your actual SSH port), TCP 80/443, and UDP
51820. Do not open UDP 1700/1812/1813 to the public internet.

Install the VPN and RADIUS packages:

```bash
sudo apt update
sudo apt install -y wireguard freeradius freeradius-rest freeradius-utils ufw
```

If enabling UFW, allow your actual SSH port before enabling it so you do not
lock yourself out. Then allow web traffic and the WireGuard endpoint. RADIUS
will be allowed later on `wg0` only:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 51820/udp
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw enable
sudo ufw status verbose
```

If SSH does not use port 22, replace `OpenSSH` with a rule for your actual
SSH port and trusted source IP before running `ufw enable`. Apply matching
rules in the VPS provider firewall.

RouterOS 7 setup previews enable `/radius incoming` on UDP 1700 and add a
router firewall rule restricted to the private RADIUS server address. The
application sends Disconnect-Requests through the WireGuard tunnel; never
expose UDP 1700 publicly. Packet-level tests pass, but verify Disconnect-ACK
behavior on a RouterOS CHR before using early disconnects with customers.

#### 2. Create the WireGuard server

Generate a server key pair. Keep the private key only on this VPS:

```bash
sudo install -d -o root -g root -m 0700 /etc/wireguard
sudo sh -c 'umask 077; wg genkey | tee /etc/wireguard/server.key | wg pubkey > /etc/wireguard/server.pub'
sudo cat /etc/wireguard/server.pub
```

Copy the displayed public key into `MIKROTIK_WIREGUARD_PUBLIC_KEY` in
`/etc/logicisp/logicisp.env`. Keep the private key out of the app environment
and repository. Create `/etc/wireguard/wg0.conf` with `sudoedit`:

```ini
[Interface]
Address = 10.77.0.1/16
ListenPort = 51820
PrivateKey = REPLACE_WITH_CONTENTS_OF_/etc/wireguard/server.key
```

Set the matching application values in `/etc/logicisp/logicisp.env`:

```dotenv
MIKROTIK_RADIUS_API_TOKEN=use-a-long-random-token
MIKROTIK_RADIUS_SERVER_IP=10.77.0.1
MIKROTIK_VPN_ENDPOINT=vpn.example.com
MIKROTIK_VPN_SUBNET=10.77.0.0/16
MIKROTIK_WIREGUARD_PUBLIC_KEY=copy-the-server-public-key-here
MIKROTIK_WIREGUARD_PORT=51820
```

Generate the API token with
`python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`. Use that same
token in the FreeRADIUS configuration below. Do not use the example values.
Start WireGuard and restrict RADIUS to VPN clients:

```bash
sudo chmod 0600 /etc/wireguard/server.key /etc/wireguard/wg0.conf
sudo systemctl enable --now wg-quick@wg0
sudo ufw allow in on wg0 from 10.77.0.0/16 to 10.77.0.1 port 1812 proto udp
sudo ufw allow in on wg0 from 10.77.0.0/16 to 10.77.0.1 port 1813 proto udp
sudo wg show
ip address show wg0
```

No IP forwarding or NAT is needed for this router-initiated tunnel; the
routers only need to reach services on the VPS itself.

#### 3. Configure FreeRADIUS

The commands below assume the repository is deployed at `/srv/logicisp` and
the Ubuntu FreeRADIUS configuration directory is `/etc/freeradius/3.0`.
Install the repository's REST module and site snippets, then edit the two
placeholders:

```bash
sudo install -o root -g freerad -m 0640 /srv/logicisp/deploy/freeradius/logicisp_rest /etc/freeradius/3.0/mods-available/logicisp_rest
sudo install -o root -g freerad -m 0640 /srv/logicisp/deploy/freeradius/logicisp /etc/freeradius/3.0/sites-available/logicisp
sudoedit /etc/freeradius/3.0/mods-available/logicisp_rest
sudoedit /etc/freeradius/3.0/sites-available/logicisp
```

Set `connect_uri` in `logicisp_rest` to your HTTPS platform domain, for
example `https://example.com`. In the `logicisp` site, replace the bearer
token placeholder with the exact `MIKROTIK_RADIUS_API_TOKEN` value. Protect
both files; the site contains an API credential.

Enable the module and site, and disable the package's public default RADIUS
site. Keep `inner-tunnel` if it is enabled:

```bash
sudo ln -s ../mods-available/logicisp_rest /etc/freeradius/3.0/mods-enabled/logicisp_rest
sudo ln -s ../sites-available/logicisp /etc/freeradius/3.0/sites-enabled/logicisp
sudo unlink /etc/freeradius/3.0/sites-enabled/default
```

The RADIUS site listens on `10.77.0.1` and sends authorize/accounting JSON to
the platform over HTTPS. Add this line once to
`/etc/freeradius/3.0/clients.conf` so only the app-generated VPN clients are
accepted:

```text
$INCLUDE /etc/freeradius/3.0/logicisp-generated/clients.conf
```

Create a private shared directory for generated files. The app account writes
the files; the `freerad` account reads them:

```bash
sudo addgroup --system logicisp-radius
sudo usermod -aG logicisp-radius logicisp
sudo usermod -aG logicisp-radius freerad
sudo install -d -o logicisp -g logicisp-radius -m 2750 /etc/freeradius/3.0/logicisp-generated
sudo install -o logicisp -g logicisp-radius -m 0640 /dev/null /etc/freeradius/3.0/logicisp-generated/clients.conf
sudo install -o logicisp -g logicisp-radius -m 0640 /dev/null /etc/freeradius/3.0/logicisp-generated/wireguard-peers.conf
```

Make FreeRADIUS start after its private listener address exists. Run
`sudo systemctl edit freeradius` and add:

```ini
[Unit]
Requires=wg-quick@wg0.service
After=wg-quick@wg0.service
```

Then validate and restart it:

```bash
sudo systemctl daemon-reload
sudo freeradius -XC
sudo systemctl enable --now freeradius
sudo systemctl status wg-quick@wg0 freeradius
```

If `freeradius -XC` reports an error, fix the reported file/line before
restarting the service. View logs with
`sudo journalctl -u freeradius -f`.

#### 4. Enroll a router and load its private configuration

In the tenant portal, create a router and keep **Central RADIUS** selected.
Choose RouterOS 7 and the required Hotspot/PPPoE service, save the setup, and
review the generated commands before pasting them into Winbox. The router
setup creates its private VPN identity; the VPS does not discover routers
automatically.

After saving or changing a RADIUS router, regenerate its server-side client
and peer files:

```bash
cd /srv/logicisp
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; cd /srv/logicisp; venv/bin/python manage.py export_radius_config --directory /etc/freeradius/3.0/logicisp-generated'
```

The exporter writes the FreeRADIUS clients and WireGuard peers with private
permissions. Apply the current peers without restarting the tunnel:

```bash
sudo bash -c 'wg syncconf wg0 <(wg-quick strip wg0; cat /etc/freeradius/3.0/logicisp-generated/wireguard-peers.conf)'
sudo freeradius -XC
sudo systemctl restart freeradius
```

Repeat the export and apply commands whenever a RADIUS router is added,
changed, or deactivated. The `syncconf` command applies the peer list from
`wg0.conf` plus the current exported LOGIC ISP peers; keep any manually
managed peers in `wg0.conf`.

Confirm the router's tunnel with `sudo wg show`. Then test a real customer
Hotspot/PPPoE login with an active subscription and review
`sudo journalctl -u freeradius -f` and the tenant router status. RADIUS status
updates when the router sends authentication/accounting traffic, not merely
when the VPN tunnel comes up. Never sell access until a real login succeeds.

The app enforces subscription expiry with `Session-Timeout`. Disconnect/CoA
is not configured, so an already authenticated session can remain online
until its previously granted timeout if access is manually suspended early.

Apply migrations, collect static files, and create the platform superuser.
The service account can read the restricted environment file through its
group membership; load it in each command's shell:

```bash
cd /srv/logicisp
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py migrate'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py collectstatic --noinput'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py createsuperuser'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py provision_platform_staff <superuser-username>'
```

The initial `logic-isp` tenant is created by the tenant migration. Log into
`https://admin.example.com/login/` with the provisioned platform superuser.
Enroll and verify an authenticator code before opening
`https://admin.example.com/django-admin/`. The platform host is exact-match
configured and must resolve through DNS and TLS. ISP owners can register at
`https://example.com/signup/` with
email verification or Google. A verified signup creates a trial tenant and its
initial Admin membership, then opens that tenant's
`https://tenant-slug.example.com/admin-portal/` dashboard. Google OAuth uses
the exact callback URL `https://example.com/signup/google/callback/`; register
it in the Google OAuth client. The email SMTP settings above are required for
OTP and welcome emails. Keep the session cookie domain on the platform's
wildcard subdomains (the default follows `PLATFORM_BASE_DOMAIN`).

New signup includes a one-day platform trial. Existing tenants are migrated
into a `Legacy review` subscription state without changing their current
tenant status; review and assign them a plan from Django Admin before applying
new billing enforcement. Add paid plans in **Billing → Platform plans** and
assign existing tenants under **Billing → Tenant subscriptions**. The tenant
owner can review invoices and renew at
`https://tenant-slug.example.com/admin-portal/billing/`. Subscription STK
payments use the platform Daraja credentials already configured on the VPS;
tenant owners do not need `.env` access. Only positive whole-number KES plans
are offered for M-Pesa checkout.

The existing worker runs platform reminder/expiry processing and Daraja STK
query reconciliation every 60 seconds by default. Configure a public HTTPS
tenant domain and SMTP before relying on billing callbacks or email reminders.
The callback handler does not treat an STK prompt or callback alone as paid:
it checks callback amount/receipt and waits for STK Query verification.

For Gmail SMTP, use a Google App Password (not the account's normal password)
and set `DEFAULT_FROM_EMAIL` to an address permitted by that mailbox. Configure
the Google OAuth web client with the callback URL above and keep its client
secret only in the restricted VPS environment file. Both tenant sign-in and
signup use this same redirect-based OAuth callback on the platform base domain;
tenant subdomains do not need separate callback URLs. The current sign-in pages
do not use Google Identity Services or require JavaScript origins. If another
Google JavaScript API is added later, add its exact HTTPS site origins (never a
wildcard) to **Authorized JavaScript origins**. Add the base domain, such as
`ispkenya.online`, to the OAuth consent screen's **Authorized domains**.
Save `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` on the VPS before
testing the "Continue with Google" buttons.

The customer and staff portals resolve tenants by hostname. Each tenant uses
the same application but receives a different subdomain and tenant-scoped
records. The Nginx wildcard host and wildcard TLS certificate are required
for these tenant portals.

With `PLATFORM_BASE_DOMAIN` configured, STK requests send their callback to
the same tenant hostname that initiated payment, so the callback is resolved
inside that tenant's data scope.

Tenant administrators can customize the customer captive portal at
`https://tenant-slug.example.com/admin-portal/portal/`. Changes remain drafts
until explicitly published; the public page continues to show the last
published version. User-uploaded logos are re-encoded and stored under the
configured media storage, so production media serving must remain restricted
to the configured web-server/storage path.

## 4. Install systemd services

Copy the included unit files and enable the WSGI web service, ASGI WebSocket
service, and background worker:

```bash
sudo cp deploy/logicisp-web.service /etc/systemd/system/
sudo cp deploy/logicisp-asgi.service /etc/systemd/system/
sudo cp deploy/logicisp-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now logicisp-web logicisp-asgi logicisp-worker
sudo systemctl status logicisp-web logicisp-asgi logicisp-worker redis-server
```

The web unit binds Gunicorn only to `127.0.0.1:8000`. The worker runs
subscription expiry, platform subscription billing, customer-payment STK
Query verification/provisioning, and MikroTik synchronization independently
of web requests. Customer M-Pesa payments remain in verification until the
worker confirms their checkout; keep this service running for purchases to
complete. Its customer-payment polling interval defaults to 10 seconds, with
each checkout queried no more often than every 30 seconds. Inspect logs with:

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

- Back up PostgreSQL and `/srv/logicisp/media` off the VPS on a scheduled
  basis. Encrypt the backup destination and keep it separate from the VPS.
- Test each backup set in an isolated restore environment, never over the
  production database or media directory:

  ```bash
  pg_dump --format=custom --file=/secure-backup/logicisp.dump logicisp
  tar --create --gzip --file=/secure-backup/logicisp-media.tar.gz \
    --directory=/srv/logicisp media
  sudo -u postgres createdb --owner=logicisp logicisp_restore_test
  pg_restore --no-owner --dbname=logicisp_restore_test \
    /secure-backup/logicisp.dump
  mkdir -p /tmp/logicisp-media-restore
  tar --extract --gzip --file=/secure-backup/logicisp-media.tar.gz \
    --directory=/tmp/logicisp-media-restore
  ```

  Verify expected rows and that representative uploaded files can be read
  from the temporary restore paths. Record the restore date and duration.
  Remove the isolated test database and temporary media only after review.
- Keep the OS, Python dependencies, Nginx, and PostgreSQL updated.
- Review logs and configure monitoring for both systemd services.
- Restrict admin access and SSH; use strong, unique passwords and MFA where
  available.
- Do not expose the MikroTik API or RADIUS ports to the public internet.
  Central RADIUS requires a private router-initiated VPN; the legacy on-site
  agent remains available as a fallback ([agent/README.md](agent/README.md)).

This deployment configures the web app and tenant routing. DNS, certificate
issuance, and live router connectivity cannot be verified until the domain
and VPS exist. M-Pesa credentials/callbacks, FreeRADIUS/VPN services, and
physical RouterOS devices must be configured and tested separately.
