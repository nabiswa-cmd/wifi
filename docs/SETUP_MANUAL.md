# LOGIC ISP Setup Manual

Applies to: master at commit `e208dac`. This manual follows the repository's `DEPLOY.md`, `README.md` and `agent/README.md`, reorganised into a start-to-finish order. Where they disagree with this file, the repository files and the code win; tell the maintainer.

**What was and was not verified.** The application test suite (298 tests) passes on this commit, and the production start-up checks refuse to run with an incomplete configuration. The steps below that touch a real domain, VPS, Let's Encrypt, Safaricom Daraja, WireGuard, FreeRADIUS and RouterOS are **not verified** here. Test each one as described in section 11 before taking customer money.

## 1. What you are building

```
Internet --> Nginx (TLS, wildcard host) --> Gunicorn (web, :8000)
                                        \-> Daphne  (WebSocket /ws/, :8001)
Worker (systemd)  : expiry, platform billing, STK verification, router sync
PostgreSQL + Redis (local)
WireGuard hub (wg0 10.77.0.1) <-- MikroTik routers (router-initiated tunnel)
FreeRADIUS (listens on wg0 only) --> HTTPS --> Django REST endpoints
```

Hosts: the apex `example.com` is the default tenant; `admin.example.com` is the platform console; every other tenant is `slug.example.com`.

## 2. Before you start

You need: a domain you control with DNS-API access (wildcard certificates need DNS-01), an Ubuntu or Debian VPS with a public IPv4 (2 vCPU / 2 GB RAM is a reasonable starting point; capacity is not measured), Safaricom Daraja credentials for the shared collection account, an SMTP mailbox (Gmail needs an App Password), optionally a Google OAuth web client, and at least one MikroTik router (RouterOS 7 recommended).

For the requested public site, set `PLATFORM_BASE_DOMAIN=ispkenya.online`; the marketing home is served on the apex and `www` host. Decide the matching values for the platform admin and VPN hosts, such as `admin.ispkenya.online` and `vpn.ispkenya.online`. The examples below use `example.com` as a placeholder.

## 3. DNS and firewall

1. `A` records for `@`, `*`, `admin` (covered by `*`) and `vpn` pointing to the VPS IP.
2. Provider firewall: allow TCP 22 (or your SSH port, restricted to your IP), TCP 80, TCP 443, UDP 51820. Never expose 5432 (PostgreSQL), 6379 (Redis), 8000/8001, or UDP 1812/1813.

## 4. Install the application

```bash
sudo apt update
sudo apt install -y git python3-venv python3-dev build-essential libpq-dev postgresql redis-server nginx
sudo systemctl enable --now redis-server

sudo -u postgres psql
# CREATE USER logicisp WITH PASSWORD 'a-long-unique-password';
# CREATE DATABASE logicisp OWNER logicisp;
# \q

sudo adduser --system --group --home /srv/logicisp logicisp
sudo install -d -o logicisp -g logicisp /srv/logicisp/media
# put the repository in /srv/logicisp (git clone or copy), then:
cd /srv/logicisp
sudo -u logicisp python3 -m venv venv
sudo -u logicisp venv/bin/pip install -r requirements.txt
```

## 5. Configure the environment

```bash
sudo install -d -o root -g logicisp -m 0750 /etc/logicisp
sudo install -o root -g logicisp -m 0640 /dev/null /etc/logicisp/logicisp.env
sudoedit /etc/logicisp/logicisp.env
```

Required values (the app refuses to start in production without them). Generate each secret separately with `python3 -c "import secrets; print(secrets.token_urlsafe(50))"`; the three encryption keys must be different from each other and from the secret key:

```dotenv
DJANGO_DEBUG=False
DJANGO_SECRET_KEY=<50+ chars>
DARAJA_CREDENTIALS_KEY=<32+ chars, separate>
MIKROTIK_CREDENTIALS_KEY=<32+ chars, separate>
PLATFORM_TOTP_ENCRYPTION_KEY=<32+ chars, separate>
DATABASE_URL=postgres://logicisp:URL_ENCODED_PASSWORD@127.0.0.1:5432/logicisp
DATABASE_SSL_REQUIRE=False
REDIS_URL=redis://127.0.0.1:6379/0
PLATFORM_BASE_DOMAIN=example.com
PLATFORM_DEFAULT_TENANT_SLUG=logic-isp
PLATFORM_ADMIN_HOST=admin.example.com
ALLOWED_HOSTS=example.com,.example.com
CSRF_TRUSTED_ORIGINS=https://example.com,https://*.example.com
SECURE_SSL_REDIRECT=True
SECURE_HSTS_SECONDS=31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS=True
DEFAULT_TIMEZONE=Africa/Nairobi

# Email (OTP and welcome mail need this)
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=you@example.com
EMAIL_HOST_PASSWORD=<app password>
DEFAULT_FROM_EMAIL="LOGIC ISP <you@example.com>"

# Optional Google sign-in
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=

# Google OAuth Web client configuration
# Authorized redirect URI: https://ispkenya.online/signup/google/callback/
# Replace ispkenya.online with the configured PLATFORM_BASE_DOMAIN if different.
# Sign-in and signup share this callback on the platform base domain.
# Authorized JavaScript origins are not used by the current redirect-based flow.

# Shared Daraja collection account
MPESA_ENV=production        # use sandbox first
MPESA_CONSUMER_KEY=
MPESA_CONSUMER_SECRET=
MPESA_SHORTCODE=
MPESA_TILL_NUMBER=
MPESA_PASSKEY=
MPESA_ACCOUNT_TYPE=TILL     # or PAYBILL
MPESA_CALLBACK_URL=

# Tenant SMS (Africa's Talking). Leave AT_* blank to keep SMS switched off.
SMS_PROVIDER=africastalking
AT_USERNAME=<your Africa's Talking app username>
AT_API_KEY=<API key from the dashboard>
AT_SENDER_ID=<approved sender ID, optional>
AT_ENV=sandbox              # change to production only after sandbox testing
SMS_DAILY_LIMIT_PER_TENANT=2000
SMS_MAX_RECIPIENTS_PER_MESSAGE=1000

# While a tenant is suspended, customers who already paid keep service until their package
# ends (portal and new purchases are off). False cuts every customer off immediately.
SUSPENDED_TENANTS_HONOUR_PAID_ACCESS=True

# Router/RADIUS (section 8)
MIKROTIK_RADIUS_API_TOKEN=<random>
MIKROTIK_RADIUS_SERVER_IP=10.77.0.1
MIKROTIK_VPN_ENDPOINT=vpn.example.com
MIKROTIK_VPN_SUBNET=10.77.0.0/16
MIKROTIK_WIREGUARD_PUBLIC_KEY=<from section 8>
MIKROTIK_WIREGUARD_PORT=51820
# MIKROTIK_V6_IPSEC_SECRET only if you run an L2TP/IPsec server for RouterOS 6
```

The SMS provider credentials are platform infrastructure and are not entered by tenants. For paid 24-hour tenant SMS activation, configure the shared Daraja values above, then sign in as the platform owner and set the price under **Django admin > SMS > SMS activation price**. A price of `0` keeps tenant activation disabled. The `process_sms` worker verifies activation payments and sends queued messages.

Keep `DJANGO_SECRET_KEY`, `DARAJA_CREDENTIALS_KEY`, `MIKROTIK_CREDENTIALS_KEY` and `PLATFORM_TOTP_ENCRYPTION_KEY` stable forever and back them up separately. Changing one makes already-saved data unreadable (Daraja credentials, derived PPPoE passwords, enrolled authenticators). Never commit this file.

## 6. Database, static files and first accounts

Run each command with the environment loaded:

```bash
cd /srv/logicisp
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py migrate'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py collectstatic --noinput'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py createsuperuser'
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py provision_platform_staff <superuser-username>'
```

The default tenant (`logic-isp`) is created by the migration. Optionally load starter packages with `manage.py loaddata apps/packages/fixtures/initial_packages.json`.

## 7. Services, Nginx and TLS

```bash
sudo cp deploy/logicisp-web.service deploy/logicisp-asgi.service deploy/logicisp-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now logicisp-web logicisp-asgi logicisp-worker
```

Wildcard certificate: use Certbot with your DNS provider's plugin (DNS-01) and request both `example.com` and `*.example.com`. Then:

```bash
sudo cp deploy/nginx-logicisp.conf /etc/nginx/sites-available/logicisp   # edit example.com and cert paths
sudo ln -s /etc/nginx/sites-available/logicisp /etc/nginx/sites-enabled/logicisp
sudo unlink /etc/nginx/sites-enabled/default 2>/dev/null
sudo nginx -t && sudo systemctl reload nginx
```

Create the monthly plan(s) tenants will pay: open `/django-admin/` > **Billing > Platform plans** > Add. Set a code (for example `monthly`), name, price in KES (whole shillings), interval 1 month, leave **Is trial** off and **Is active** on. The one-day trial plan already exists; its length is fixed at one day in code. Until at least one paid plan exists, tenants cannot renew.

SMS: create an Africa's Talking account and application, put its username and API key in the environment, test with `AT_ENV=sandbox` (sandbox does not deliver to real phones), then switch to `production`. A custom sender ID needs approval from Africa's Talking and the mobile networks. The worker sends queued messages every 15 seconds (`process_sms`); you can also run `manage.py process_sms` by hand.

Keep the worker running at all times: customer M-Pesa payments stay in verification until the worker confirms them. By default it checks for payments every 2 seconds, while each checkout is queried at most once every 30 seconds to avoid unnecessary Daraja requests. If using the authenticated external scheduler instead, ensure it runs `/api/internal/run-scheduled-tasks/`.

Smoke test:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://example.com/
curl -s -o /dev/null -w '%{http_code}\n' https://admin.example.com/login/
sudo systemctl is-active logicisp-web logicisp-asgi logicisp-worker nginx postgresql redis-server
```

A custom domain per tenant is not self-service. It needs DNS, a certificate covering it, an Nginx `server_name`, and edits to `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`. Do not offer it until you have tested that process.

## 8. WireGuard and FreeRADIUS (agent-free router access)

Skip this section only if every router will use the legacy agent (section 10).

```bash
sudo apt install -y wireguard freeradius freeradius-rest freeradius-utils ufw
sudo ufw allow OpenSSH && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp && sudo ufw allow 51820/udp
sudo ufw default deny incoming && sudo ufw default allow outgoing && sudo ufw enable

sudo install -d -o root -g root -m 0700 /etc/wireguard
sudo sh -c 'umask 077; wg genkey | tee /etc/wireguard/server.key | wg pubkey > /etc/wireguard/server.pub'
sudo cat /etc/wireguard/server.pub     # put this in MIKROTIK_WIREGUARD_PUBLIC_KEY
```

Create `/etc/wireguard/wg0.conf`:

```ini
[Interface]
Address = 10.77.0.1/16
ListenPort = 51820
PrivateKey = <contents of /etc/wireguard/server.key>
```

```bash
sudo chmod 0600 /etc/wireguard/server.key /etc/wireguard/wg0.conf
sudo systemctl enable --now wg-quick@wg0
sudo ufw allow in on wg0 from 10.77.0.0/16 to 10.77.0.1 port 1812 proto udp
sudo ufw allow in on wg0 from 10.77.0.0/16 to 10.77.0.1 port 1813 proto udp
```

FreeRADIUS:

```bash
sudo install -o root -g freerad -m 0640 deploy/freeradius/logicisp_rest /etc/freeradius/3.0/mods-available/logicisp_rest
sudo install -o root -g freerad -m 0640 deploy/freeradius/logicisp      /etc/freeradius/3.0/sites-available/logicisp
sudoedit /etc/freeradius/3.0/mods-available/logicisp_rest   # connect_uri = https://example.com
sudoedit /etc/freeradius/3.0/sites-available/logicisp       # bearer token = MIKROTIK_RADIUS_API_TOKEN
sudo ln -s ../mods-available/logicisp_rest /etc/freeradius/3.0/mods-enabled/logicisp_rest
sudo ln -s ../sites-available/logicisp /etc/freeradius/3.0/sites-enabled/logicisp
sudo unlink /etc/freeradius/3.0/sites-enabled/default
echo '$INCLUDE /etc/freeradius/3.0/logicisp-generated/clients.conf' | sudo tee -a /etc/freeradius/3.0/clients.conf

sudo addgroup --system logicisp-radius
sudo usermod -aG logicisp-radius logicisp && sudo usermod -aG logicisp-radius freerad
sudo install -d -o logicisp -g logicisp-radius -m 2750 /etc/freeradius/3.0/logicisp-generated
sudo install -o logicisp -g logicisp-radius -m 0640 /dev/null /etc/freeradius/3.0/logicisp-generated/clients.conf
sudo install -o logicisp -g logicisp-radius -m 0640 /dev/null /etc/freeradius/3.0/logicisp-generated/wireguard-peers.conf
sudo systemctl edit freeradius     # add [Unit] Requires=wg-quick@wg0.service  After=wg-quick@wg0.service
sudo systemctl daemon-reload
sudo freeradius -XC && sudo systemctl enable --now freeradius
```

If `freeradius -XC` reports an error, fix it before restarting. Restart the web and worker services after changing the environment file.

## 9. First tenant and first router

1. Sign in at `https://admin.example.com/login/`, enrol the authenticator.
2. Register a test ISP at `https://example.com/signup/` (or add one in Django Admin) and confirm the email code arrives.
3. In that tenant's portal go to **Router Setup**, add a router with **Central RADIUS**, RouterOS 7, save, review the preview, back up the router, paste it in Winbox Terminal, and upload the tenant `login.html`.
4. On the VPS export and apply the router's server side, and repeat whenever a RADIUS router is added, changed or deactivated:

```bash
cd /srv/logicisp
sudo -u logicisp sh -c 'set -a; . /etc/logicisp/logicisp.env; set +a; venv/bin/python manage.py export_radius_config --directory /etc/freeradius/3.0/logicisp-generated'
sudo bash -c 'wg syncconf wg0 <(wg-quick strip wg0; cat /etc/freeradius/3.0/logicisp-generated/wireguard-peers.conf)'
sudo freeradius -XC && sudo systemctl restart freeradius
sudo wg show
```

5. Check `sudo journalctl -u freeradius -f` while a real test device logs in with a paid subscription.

## 10. Legacy agent and operator utilities

**Legacy agent** (only when a router cannot use the VPN): add the router with **Legacy on-site agent**, download the agent package, copy the one-time settings shown on the page into the agent's `.env` with the router API password, then run it on a machine on the router's LAN (Linux: `python3 -m venv venv; pip install -r requirements.txt; python agent.py`; Windows: PowerShell steps on the setup page; autostart with `agent/nabiswa-agent.service` or Task Scheduler). Details: `agent/README.md`. Rotate the token from the portal if lost.

**Operator utilities**:

```bash
manage.py provision_platform_staff <username>     # grant platform access
manage.py reset_platform_staff_mfa <username>     # clear a lost authenticator
manage.py export_radius_config --directory <dir>  # see section 9
```

## 11. Go-live test plan (do all before charging customers)

1. Daraja sandbox: set `MPESA_ENV=sandbox`, pay a package with the sandbox number, confirm the payment becomes Success only after verification, and that a repeated callback does not double-activate.
2. Platform billing: renew a test tenant's plan by STK prompt; confirm the trial/renewal dates.
3. Router: real login through Hotspot (and PPPoE if used), appears in **Connections** and the router shows **Connected**; session ends at expiry (disconnect is by timeout; CoA is not configured).
4. Backups: take a backup and restore it into a scratch database (section 12) before relying on it.
5. Security: confirm 5432, 6379, 8000, 8001, 1812/1813 are not reachable from the internet (`nmap` from another host).
6. SMS: in sandbox, queue a message to your own number from a test tenant, confirm the recipient row shows "Accepted by provider", then repeat once in production with a single real number.
7. Suspension: suspend a test tenant with an unexpired paid customer; confirm the portal shows the notice, a purchase is blocked, and the paid customer stays online until expiry.
8. Email: signup code, welcome message and password flows arrive.

## 12. Backups and upkeep

Back up PostgreSQL and `/srv/logicisp/media` off the VPS, encrypted, on a schedule:

```bash
pg_dump --format=custom --file=/secure-backup/logicisp.dump logicisp
tar --create --gzip --file=/secure-backup/logicisp-media.tar.gz --directory=/srv/logicisp media
```

Prove a restore into a scratch database (`createdb logicisp_restore_test; pg_restore --no-owner --dbname=logicisp_restore_test ...`) and record the date. Also back up the four key values from section 5 somewhere separate, since backups are useless without them. Keep the OS, Python packages, Nginx and PostgreSQL patched. Watch `journalctl -u logicisp-web -u logicisp-worker -u logicisp-asgi -f`.

## 13. Upgrading

```bash
cd /srv/logicisp && sudo -u logicisp git pull
sudo -u logicisp venv/bin/pip install -r requirements.txt
# then migrate and collectstatic as in section 6
sudo systemctl restart logicisp-web logicisp-asgi logicisp-worker
```

Back up the database before every upgrade.

## 14. Local trial (no VPS)

```bash
python -m venv venv && source venv/bin/activate     # Windows: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
# hosts file: 127.0.0.1 logicisp.test admin.logicisp.test new-isp.logicisp.test
python manage.py migrate && python manage.py createsuperuser
python manage.py provision_platform_staff <superuser-username>
python manage.py runserver
```

Use `http://admin.logicisp.test:8000/login/` and `http://new-isp.logicisp.test:8000/`. Development settings use SQLite with `DJANGO_DEBUG=True` and `SECURE_SSL_REDIRECT=False`.

## 15. Troubleshooting

| Problem | Check |
|---|---|
| App will not start in production | The error lists every missing or weak setting; fix them all |
| 400 Bad Request / CSRF failures | `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` include the exact host with `https://` |
| Payments stay Pending | Worker running; Daraja credentials and `MPESA_CALLBACK_URL` correct; tenant hostname reachable from Safaricom |
| No live updates | Redis running and `REDIS_URL` set; `logicisp-asgi` active; Nginx `/ws/` block present |
| Router never Connected | `sudo wg show` handshake, `freeradius -X` output, peers exported and applied, `login.html` uploaded |
| Authenticator rejected | Server clock in sync (NTP); otherwise `reset_platform_staff_mfa` |
| Emails missing | SMTP values; Gmail needs an App Password |

## 16. Security housekeeping

The repository's git history contains an old file with production-style credentials from earlier commits (found in the Stage 1 audit). Treat those credentials as compromised: rotate the Daraja keys and passkey, the Gmail app password, the agent and task tokens and the database password, then ask the maintainer to purge history. Do not reuse any value that ever appeared in a committed file.
