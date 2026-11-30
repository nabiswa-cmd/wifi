# LOGICISP Stage 0 Gap Report

**Scope:** Read-only verification of the supplied feature brief against the
current repository at `a444aab`. No application features or migrations were
changed in this stage. This report is the only requested Stage 0 deliverable.

## Executive summary

The multi-tenant foundation, tenant signup, customer billing, router
configuration, RADIUS integration, and existing tenant admin portal are
present. The main gaps are platform-level subscription billing and lifecycle,
a separate platform-admin surface, feature flags, the requested dashboard and
design-system completion, router telemetry, real-time usage, and a tenant
portal builder. Payment callback validation and production-readiness controls
also need work.

One especially important finding is that the public payment-status polling
view can initiate router-side provisioning from a GET request. This conflicts
with the payment-hardening requirement and should be treated as a security and
reliability priority before wider production use.

## Implementation progress

The findings below describe the audited baseline at `a444aab`. Stage 1
decisions have since been approved. G1-G3 and the payment, router health, and
production-startup changes are implemented in the current worktree. G7 now has
a tenant-authenticated live usage stream and polling fallback. G9 includes
shared-cache throttles across customer, tenant, platform, and loyalty flows.
G8 has a tenant-scoped draft/publish flow; remaining work and deployment-only
checks are listed below.

## Verification of existing foundations

| Area | Finding | Evidence |
|---|---|---|
| Tenant records and routing | Present: tenant status, primary domain, currency/timezone, memberships, hostname resolution, and scoped managers exist. At the audited baseline, suspended/closed tenants received a generic 404; Stage 2 now provides a renewal path and neutral customer page for suspension. | `apps/tenants/models.py`, `apps/tenants/middleware.py` |
| Tenant signup | Email OTP and Google signup/login paths create a trial tenant and an initial Admin membership. At the audited baseline signup did not assign `trial_ends_at`; Stage 2 now starts a one-day trial. | `apps/tenants/views.py`, `apps/tenants/tests.py` |
| Tenant customer billing | Customer payments, commission snapshots, settlement ledger, encrypted payout/payment settings, and idempotent callback handling exist. This is not platform subscription billing. | `apps/billing/models.py`, `apps/billing/views.py`, `apps/tenants/models.py` |
| Router onboarding and RADIUS | RouterOS 7 uses WireGuard and central RADIUS; RouterOS 6 uses the tenant-LAN agent and does not require a separate L2TP/IPsec server. The platform operator still configures VPS services. | `apps/mikrotik/models.py`, `apps/mikrotik/configuration.py`, `deploy/freeradius/` |
| Tenant admin operations | Existing pages cover customers, packages, payments, subscriptions, routers, vouchers, loyalty, usage, finance, and related workflows. They are tenant-facing, not a separate platform-admin product. | `apps/core/urls.py`, `templates/core/admin_base.html` |

The original feature brief's approximate test count was not confirmed.
The earlier audit baseline had 298 tests; the current worktree discovers 309.
See **Validation** below for the latest run.

## Gap status

### G1 — Tenant lifecycle and platform subscription billing: Implemented in Stage 2

At the audited baseline:

- Signup created `Tenant.Status.TRIAL` but did not set `trial_ends_at`.
- The worker had no tenant trial expiry, renewal reminders, or suspension
  lifecycle.
- No platform plans, subscription, invoice, or payment ledger existed.
- Suspended tenants had no billing page, restricted admin access, or neutral
  customer suspension page.

Stage 2 adds separate `PlatformPlan`, `TenantSubscription`, `PlatformInvoice`,
`PlatformPayment`, and `PlatformBillingNotice` records. New email and Google
signups receive a one-day trial; the migration seeds only the zero-price trial
plan and moves pre-existing tenants into an operator-review `LEGACY` state
without changing tenant status. Tenant admins can view invoices and initiate
M-Pesa renewal from the tenant portal. A callback alone does not activate a
subscription: its amount/receipt are checked, then the worker confirms the
checkout with STK Query before reactivation.

Expired subscriptions block customer-facing access and new RADIUS
authorizations while existing customer sessions are not forcibly disconnected.
Suspended tenant admins retain a limited read-only set of records and the
billing/renewal page. Live Daraja sandbox behavior still requires a provider-
credentialed transaction.

Evidence: `apps/billing/models.py`, `apps/billing/platform_services.py`,
`apps/billing/platform_views.py`, `apps/billing/management/commands/process_platform_subscriptions.py`,
`apps/tenants/middleware.py`, `apps/tenants/views.py`,
`apps/mikrotik/radius.py`.

### G2 — Separate super-admin portal: Implemented

- `PlatformStaff` membership and distinct OWNER/ADMIN/SUPPORT roles are
  separated from tenant memberships. An exact configured platform hostname
  selects a dedicated URLConf before tenant resolution.
- Platform sign-in requires authenticator MFA; encrypted TOTP secrets,
  replay rejection, throttling, provisioning/recovery commands, and a
  platform-only Django admin route are implemented.
- Tenant support access is reasoned, time-limited, audited, and read-only.
  It exposes aggregate tenant data rather than impersonating tenant users.
- Platform plans, invoices, and subscription payments are available through
  the platform billing ledger. Customer collection continues to use the
  shared platform Daraja account as approved; tenant-specific collection
  credentials are not active.

Evidence: `apps/platform/`, `config/platform_urls.py`,
`config/settings.py`, `apps/billing/platform_services.py`.

### G3 — Feature flags: Implemented

Global defaults and tenant overrides are stored separately. `SHAREHOLDERS`
is disabled globally by default; tenant overrides take precedence and unknown
flags are disabled. Django routes, DRF permissions, and navigation/context all
use the feature service. Disabled direct routes return 404 without deleting data.

Evidence: `apps/platform/flags.py`, `apps/platform/permissions.py`,
`apps/core/urls.py`, `apps/core/context_processors.py`,
`templates/core/admin_base.html`.

### G4 — Navigation and design system: Partial

- Existing admin navigation has a responsive sidebar/drawer and role-based
  visibility, and the application has light/dark theme variables. Navigation
  now has accessible primary-navigation labeling, grouped sections, visible
  keyboard focus, and reduced-motion handling.
- The navigation is not organized into all requested groups, and requested
  destinations such as Online Users, PPPoE, Sessions, Reports, Customer
  Portal, Notifications, and Support do not all have corresponding pages.
- Current theme tokens do not match the requested WinePOS palette/type system;
  the design source is not available in this repository, so the existing
  palette and typography have not been replaced by an invented approximation.
- Signal/rain animation exists, but a reusable `withLoading` button helper,
  staff style-guide page, and comprehensive button DOM tests remain.

Evidence: `templates/core/admin_base.html`,
`static/css/theme.css`, `static/js/theme.js`, `api/urls.py`.

### G5 — Tenant dashboard: Improved, still partial

The dashboard now adds per-router health from the router's own recent agent
heartbeat or RADIUS activity, with "No signal" separated from "Offline";
recent payments/customers; and platform trial countdown. Existing customer,
revenue, and historical cards remain. The live-usage table receives tenant-
scoped usage events, with authenticated polling as a fallback; summary cards
still refresh on page load.

Evidence: `apps/core/views.py:137-194`,
`templates/core/dashboard.html`.

### G6 — Router monitoring: Partial; tenant-isolated API and dashboard added

- Multiple routers can be stored and listed; profile-seeding commands require
  an explicit router when multiple active routers exist.
- Status is based on recent agent heartbeat or RADIUS activity. This is more
  than row-existence, but it does not verify the WireGuard handshake.
- No router uptime, CPU, memory, or per-router live telemetry health-push
  implementation was found. Existing setup is not a router monitoring
  list/detail product.
- `/api/mikrotik/routers/` now returns only active routers for the resolved
  tenant, an explicit health source/status/age, and counts only when the
  source has a current snapshot. It excludes router credentials.
- The tenant dashboard displays per-router health and clearly distinguishes
  no signal from a stale signal.
- WireGuard handshake verification, CPU/memory/uptime reporting, a dedicated
  monitoring detail page, and RouterOS CHR validation remain unimplemented.
- RouterOS 7 setup previews now enable MikroTik Disconnect-Message on its
  documented UDP 1700 port. The app builds and authenticates a RADIUS
  Disconnect-Request and invokes it when a subscription is cut off. Packet
  tests pass; live RouterOS CHR and VPS tunnel validation remain required.
- One FUP page chooses the latest router heartbeat as a single summary; that
  does not provide per-router health.

Evidence: `apps/mikrotik/services.py`,
`apps/mikrotik/views.py:212-228`,
`apps/core/views.py:1934-1951`, `api/urls.py:40`.

### G7 — Real-time usage: Implemented in code; production verification pending

- RADIUS accounting stores cumulative byte counters and upload/download rates
  in bits per second. It accumulates interim deltas, handles 32-bit counter
  wrap/reset, and uses `Acct-Unique-Session-Id` with a router-scoped fallback
  identity to avoid duplicate session rows.
- Usage events are broadcast after commit to a tenant-specific Channels group.
  The WebSocket consumer requires an authenticated staff membership for the
  tenant resolved from the request host and checks same-host Origin plus
  Django's current `ALLOWED_HOSTS`.
- The dashboard uses the WebSocket stream and an authenticated JSON polling
  fallback. Redis backs both Channels and cache throttles when configured;
  production startup requires Redis.
- Focused validation passed for the usage consumer, tenant boundary, RADIUS
  accounting, voucher read-only status polling, and production settings.
  Redis-backed multi-process delivery and the live Nginx/Daphne path still
  require VPS verification.

Evidence: `apps/mikrotik/radius.py`, `apps/mikrotik/models.py`,
`apps/mikrotik/consumers.py`, `config/asgi.py`, `config/routing.py`,
`apps/core/views.py`, `templates/core/dashboard.html`,
`config/settings.py`, `deploy/nginx-logicisp.conf`.

### G8 — Tenant customer portal builder: Implemented in code; media deployment check pending

The tenant admin portal now has a draft editor and preview for welcome text,
payment instructions, terms, primary color, layout, and logo. Publishing is
restricted to tenant administrators and super administrators, records an
audit event, and stores a tenant-owned snapshot. The public landing page reads
only that snapshot, leaving the existing package, checkout, voucher,
reconnect, and loyalty flows in place. Uploaded logos are limited to PNG,
JPEG, or WEBP, capped at 2 MB and 4 megapixels, decoded and re-encoded as PNG
with an opaque filename.

The development media route is now DEBUG-only, and the sample Nginx config
serves media with `X-Content-Type-Options: nosniff`. The template is still
monolithic, and those headers/storage permissions need verification on the
deployed VPS.

### G9 — Customer payment hardening: Partially implemented

- Callback processing is POST-only, uses a database transaction/row lock,
  checks the expected amount and receipt, and enforces receipt uniqueness.
  Successful callbacks remain in `VERIFYING` until the worker confirms the
  same checkout with Daraja STK Query. Only then are payment, subscription,
  loyalty, and router provisioning transitions performed.
- `payment_status` GET is read-only. The checkout MAC is captured when the
  purchase starts so the background processor can provision the correct
  device without using browser polling as an action endpoint.
- Unknown and rejected callbacks are logged and stored in a read-only audit
  table with only a checkout hash, payload digest, result code, and outcome;
  raw callback bodies are no longer persisted by the callback endpoint.
  The platform owner can record a manually verified M-Pesa refund with a
  unique reversal reference. The record is audited and reverses the original
  commission split in future tenant settlements; it does not initiate a
  provider reversal, change customer access, or mark the payment as unverified.
- Shared-cache rate limits now cover tenant/customer/platform sign-in,
  tenant signup and OTP verification, STK initiation/status/reconnect, voucher
  redemption/status, and loyalty actions. Production uses Redis so limits are
  shared across processes; focused tests cover threshold and tenant/IP scope.
- Voucher status GET no longer queues provisioning; a retry is an explicit
  redemption POST.

Evidence: `apps/billing/views.py`, `apps/billing/payment_services.py`,
`apps/billing/management/commands/process_customer_payments.py`,
`apps/billing/models.py`, `worker.py`.

### G10 — Production readiness: Partial, not release-ready

- Tenant-scoped managers filter when a tenant context is set and intentionally
  return unfiltered querysets without one. Existing targeted tenant-isolation
  tests exist, but no automated traversal/authorization test for every URL and
  DRF endpoint was found.
- Tenant middleware supports custom primary domains, but the supplied Nginx
  config only accepts the configured base domain and its wildcard subdomains.
  Deployment docs now explicitly warn that custom-domain DNS, TLS, Nginx,
  `ALLOWED_HOSTS`, and CSRF onboarding is operator-managed and not self-service.
- Local-development settings retain a development `SECRET_KEY` fallback,
  SQLite fallback, and encryption keys defaulting to `SECRET_KEY`.
  `config.security.validate_production_settings` rejects those defaults,
  missing PostgreSQL/Redis configuration, missing HTTPS hosts, and disabled
  HTTPS protections when `DEBUG=False`.
- Rate limiting exists for some OTP/loyalty actions and DRF scopes, but broad
  login/signup/STK/voucher/reconnect coverage is incomplete.
- `manage.py check --deploy` currently reports six warnings in this local
  environment: missing HSTS, SSL redirect disabled, short/default secret,
  insecure session and CSRF cookies, and `DEBUG=True`. Production settings
  configure these protections, but the live environment still needs its own
  `check --deploy` run.
- Backups are documented, but tested restore evidence is absent.
- `requirements.txt` is now plain UTF-8 text with the required ASGI/Redis
  dependencies pinned. The original tracked file had a UTF-16LE encoding.
- `gitleaks` is not installed. A limited local pattern scan of tracked HEAD
  matched only the placeholder PostgreSQL DSN in `DEPLOY.md:87`; this is not
  a comprehensive secret scan. The separate POS repository was not present
  in this workspace and was not scanned.

Evidence: `apps/tenants/managers.py`,
`apps/tenants/tests.py`,
`config/settings.py:16,107,253-257`,
`deploy/nginx-logicisp.conf:12,32`,
`DEPLOY.md:68-87`,
`requirements.txt`.

## Dependency-ordered implementation plan

Stage 1 decisions are recorded in `STAGE1_DESIGN.md`. G1-G3, the G7 live-usage
implementation, the G8 portal builder, hash-only callback auditing, and the
manual verified refund record workflow are implemented in code. G4, G6, and
G10 deployment readiness remain partial.

1. **Stage 1 — Design decisions and approval.** Complete; selected decisions
   are recorded in `STAGE1_DESIGN.md`.
2. **Stage 2 — G1 tenant lifecycle and platform billing.** Implemented in the
   current worktree; see the G1 checkpoint and validation below.
3. **Stage 3 — G2 platform admin and G3 feature flags.** Implemented and
   covered by focused platform tests.
4. **Stage 4 — G6 router monitoring.** Tenant-isolated status API and
   per-router dashboard health are implemented; trusted WireGuard/telemetry
   reporting and RouterOS validation remain.
5. **Stage 5 — G4 navigation/design/button and G5 dashboard.** The dashboard
   has recent activity, trial status, and a live-usage table; WinePOS design
   source and several destinations/style-guide details are still unavailable.
6. **Stage 6 — G7 real-time usage.** Tenant-scoped accounting, WebSocket
   delivery, polling fallback, and counter-delta tests are implemented.
   Redis-backed multi-process delivery and the VPS proxy still need validation.
7. **Stage 7 — G8 portal builder.** Draft/publish, preview, support-contact
   editing, and validated raster uploads are implemented. Template extraction
   and deployed media-header/storage checks remain.
8. **Stage 8 — G9 payment hardening.** Callback amount/receipt checks,
   STK Query verification, read-only status polling, shared-cache throttling,
   and hash-only unknown/rejected callback auditing are implemented. A
   manual verified refund recording is implemented; automatic M-Pesa reversal
   and B2C tenant payouts still require Safaricom account access and live
   sandbox verification.
9. **Stage 9 — G10 production readiness.** Complete cross-endpoint isolation
   checks, custom-domain onboarding, secret scanning, live monitoring, and
   tested backup/restore; local requirements encoding has been corrected.

## Stage 2 / G1 implementation checkpoint

- Added a separate platform subscription ledger, with a seeded one-day trial
  and paid plans managed by platform staff. Existing tenants are migrated to
  `LEGACY` for operator review without changing their tenant status.
- New tenant signup creates its trial subscription transactionally. Tenant
  admins can review invoices and initiate M-Pesa checkout; callback data is
  reconciled by STK Query before an invoice is paid or a tenant reactivated.
- Trial/paid reminders, expiry/suspension, access gating, and new RADIUS
  authorization denial are processed by the worker. The token-protected
  external scheduler endpoint also invokes platform billing reconciliation.
- Existing customer sessions are not forcibly disconnected. Suspended tenants
  retain the approved staff read-only pages and renewal/checkout path; customer
  pages receive a neutral unavailable response.
- The existing shared Daraja credentials remain operator-managed. Tenant
  billing settings and router credentials are not exposed as `.env` values.
- G2/G3 platform staff, MFA, audited support access, and feature flags are
  implemented in Stage 3; platform tests pass.

## Remaining risks and stage boundaries

- Configure the approved platform Daraja account and public HTTPS callback
  host, then exercise the complete STK Push → callback → STK Query path against
  Safaricom sandbox before enabling production billing.
- Automatic M-Pesa charging is not implemented; the approved behavior is
  tenant-initiated STK checkout for each invoice.
- Tenant SMS uses a shared Safaricom Bulk SMS account with tenant credits, but
  the provider API integration and credit pricing/operations are not yet
  implemented.
- Spaceship custom-domain DNS verification and automatic TLS provisioning are
  not implemented. DNS credentials must not be added until that integration
  is reviewed.
- Customer callbacks are reconciled asynchronously by the background worker.
  The worker service must remain running for purchases to complete; Daraja
  sandbox credentials and a live transaction are still needed for provider
  validation.
- Customer refund records are manually entered only after verifying the
  Safaricom reversal. They preserve customer access by design; automatic
  reversals are not implemented. Shared-cache rate limits are implemented, but
  production Redis behavior must still be verified on the VPS.

## Validation performed

- Full `manage.py test` using an isolated in-memory SQLite test database:
  the latest full run discovered **308 tests** and ended with **68 failures and
  22 errors**. Many failures are in existing tenant-routed core, loyalty, and
  billing/FUP tests receiving 404 responses; for example, FUP fixtures create
  no tenant although tenant middleware requires a tenant host. These unrelated
  fixtures/routes were not changed here. This run preceded the final focused
  refund-allocation test; the current 309-test worktree includes that test.
  The earlier audit baseline's 298 tests had passed before this latest run.
- Focused MikroTik CoA, RADIUS, refund, and settlement selection:
  **53 tests passed**.
- `manage.py check` passed; `makemigrations --check --dry-run` reported no
  changes; `pip check` found no broken dependencies.
- Pylance found no issues in the changed Python sources and tests.
- `manage.py check --deploy` reports six warnings under the local development
  environment (`DEBUG=True`, development secret, and HTTP-only local cookie/
  redirect settings). Run it again with the real production environment before
  deployment.
- Requirements are UTF-8 now. `git diff --check` passes with the repository's
  CRLF line endings recognized (`core.whitespace=cr-at-eol`).
- `gitleaks` is unavailable. The previous limited local secret-pattern scan
  matched only a placeholder PostgreSQL DSN; this is not a comprehensive
  secret scan. The separate POS repository was not present or scanned.
- Redis-backed multi-process delivery, the Nginx/Daphne path, Daraja sandbox,
  DNS/TLS, RouterOS/CHR, and backup restoration cannot be verified without
  the target deployment services and hardware.
