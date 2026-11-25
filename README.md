# LOGIC ISP

LOGIC ISP is a Django-based, multi-tenant billing and operations platform for
Wi-Fi and ISP providers. It supports customer billing, MikroTik Hotspot and
PPPoE workflows, and tenant-specific administration.

## Current capabilities

- Platform superusers create tenants and assign an active tenant Admin.
  Tenants are resolved by custom domain or wildcard subdomain.
- Tenant-scoped customer, package, subscription, payment, voucher, loyalty,
  finance, and router operations, with role-based staff access and audit logs.
- Customer M-Pesa STK collection uses the shared platform Daraja account.
  Callbacks are routed through the tenant hostname that initiated payment.
- Customer collections go to the central LogicISPWallet Daraja account.
  Platform admins can save encrypted per-tenant Daraja credentials for later
  use. The platform commission defaults to 5% (configurable per tenant), and
  tenant settlement destinations are encrypted; manual transfers are recorded
  by a platform admin and automated B2C payouts are not enabled.
- Router setup provides a reviewable RouterOS 6/7 configuration preview for
  Hotspot, PPPoE, or both. It does not apply commands automatically.
- Routers can use central RADIUS over a private WireGuard (RouterOS 7) or
  L2TP/IPsec (RouterOS 6) tunnel, with tenant-scoped authentication,
  accounting, expiry enforcement, and agent-free Hotspot MAC authentication.
  A management command exports private FreeRADIUS clients and VPN peer
  configuration for VPS operators to apply.
- The legacy on-site agent remains supported as a fallback. It polls
  authenticated jobs over HTTPS, applies Hotspot/PPPoE account operations on
  the LAN, and reports job results and router status.
- The billing engine, customer and staff portals, vouchers, loyalty, reports,
  and light/dark themes are implemented in the Django application.
- Tenant Admins manage team access, customer-facing package/router profiles,
  and loyalty settings/rewards in the tenant portal. Staff invitations use a
  one-time password setup link sent by the configured email service. Team roles
  are tenant-specific; shareholder and platform-company administration remain
  outside tenant self-service.

## Readiness and external setup

The codebase is suitable for local tenant-onboarding tests. A production
launch still requires a purchased domain, wildcard DNS and TLS, a configured
VPS, shared Daraja credentials, configured FreeRADIUS/VPN services, and a
physical MikroTik router. The setup preview must be reviewed and backed up
before applying it to an existing router. No live Safaricom, domain, VPS,
RADIUS, VPN, or RouterOS connectivity is verified by the local test suite.
Configure outbound email (`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and
`DEFAULT_FROM_EMAIL`) before inviting tenant staff so password setup links can
be delivered.

## Running locally

```bash
python -m venv venv
# Windows PowerShell:
.\venv\Scripts\Activate.ps1
# macOS/Linux:
# source venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` if you do not already have a local `.env`.
The example uses SQLite and `logicisp.test`; keep your actual `.env` private.
For wildcard tenant testing, add the following line to your hosts file
(Windows: run Notepad as Administrator and open
`C:\Windows\System32\drivers\etc\hosts`; macOS/Linux: edit `/etc/hosts`):

```text
127.0.0.1 logicisp.test admin.logicisp.test new-isp.logicisp.test
```

Add a hosts entry for each tenant slug you create. Then run:

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py loaddata apps/packages/fixtures/initial_packages.json
python manage.py runserver
```

Provision the Django superuser for platform access, then sign in on the
separate platform host:

```bash
python manage.py provision_platform_staff <superuser-username>
```

Visit `http://admin.logicisp.test:8000/login/`, enroll an authenticator app
with the setup key, and verify a six-digit code. The built-in admin is then at
`http://admin.logicisp.test:8000/django-admin/`. Add tenants under
**Tenants > Tenants** and assign each tenant an active Admin or Super Admin
membership. Test the tenant at
`http://new-isp.logicisp.test:8000/`. If using a custom `.env`, set
`PLATFORM_BASE_DOMAIN=logicisp.test`, `PLATFORM_DEFAULT_TENANT_SLUG=logic-isp`,
`PLATFORM_ADMIN_HOST=admin.logicisp.test`,
`DJANGO_DEBUG=True`, and `SECURE_SSL_REDIRECT=False`.

## VPS deployment

The production target is a VPS with PostgreSQL, Nginx, Gunicorn, and
systemd-managed web and worker services. The platform domain uses
`logic-isp` at the apex and tenant slugs as wildcard subdomains. Follow
[DEPLOY.md](DEPLOY.md) for DNS, TLS, tenant admin onboarding, service units,
and backups.

Central RADIUS configuration and production firewall requirements are
described in [DEPLOY.md](DEPLOY.md). The optional legacy MikroTik agent remains
a separate on-site process near the router; see [agent/README.md](agent/README.md).
Tenant onboarding can be tested locally with a configured
`PLATFORM_BASE_DOMAIN` and wildcard hosts before the production domain and VPS
are ready.
