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
MIKROTIK_RADIUS_API_TOKEN=generate-a-separate-long-random-token
MIKROTIK_RADIUS_SERVER_IP=10.77.0.1
MIKROTIK_VPN_ENDPOINT=vpn.example.com
MIKROTIK_VPN_SUBNET=10.77.0.0/16
MIKROTIK_WIREGUARD_PUBLIC_KEY=base64-server-wireguard-public-key
MIKROTIK_WIREGUARD_PORT=51820
MIKROTIK_V6_IPSEC_SECRET=generate-a-separate-long-random-secret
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
DEFAULT_FROM_EMAIL="LOGIC ISP <your-mailbox@gmail.com>"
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
these steps before selecting **Central RADIUS** in a tenant portal. They cover
the recommended RouterOS 7 WireGuard path. RouterOS 6 uses L2TP/IPsec and needs
a separately configured L2TP server; do not select RouterOS 6 until that
server is installed and tested.

#### 1. DNS, packages, and firewall

Create a DNS `A` record such as `vpn.example.com` pointing to the VPS public
IPv4 address. Use that hostname for `MIKROTIK_VPN_ENDPOINT`; it must resolve
from the router and contain no URL scheme or port. In the VPS provider's
firewall, allow inbound TCP 22 (or your actual SSH port), TCP 80/443, and UDP
51820. Do not open UDP 1812/1813 to the public internet.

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
secret only in the restricted VPS environment file. In Google Cloud, add each
deployed domain exactly to **Authorized JavaScript origins**, for example
`https://example.com` and `https://tenant-slug.example.com`; wildcard origins
may not satisfy Google's origin validation.
Enable Google Identity Services and save `GOOGLE_OAUTH_CLIENT_ID` and
`GOOGLE_OAUTH_CLIENT_SECRET` on the VPS before testing One Tap or the "Continue
with Google" button.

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
- Do not expose the MikroTik API or RADIUS ports to the public internet.
  Central RADIUS requires a private router-initiated VPN; the legacy on-site
  agent remains available as a fallback ([agent/README.md](agent/README.md)).

This deployment configures the web app and tenant routing. DNS, certificate
issuance, and live router connectivity cannot be verified until the domain
and VPS exist. M-Pesa credentials/callbacks, FreeRADIUS/VPN services, and
physical RouterOS devices must be configured and tested separately.
