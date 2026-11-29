# LOGICISP Stage 1 Design

**Status:** Design decisions approved. G1-G3 are implemented; G9 payment
verification and read-only status polling are partly implemented. G4-G8 and
G10 remain in progress.

## 1. Tenant lifecycle and platform billing (G1)

Keep the platform subscription ledger separate from customer
`billing.Payment`, `TenantSettlement`, and tenant collections. The platform
ledger uses:

- `PlatformPlan`: name, amount, currency, billing interval, active flag,
  optional nullable limits (routers, staff, customers), and a seeded free
  one-day trial plan. Paid prices are entered by platform staff.
- `TenantSubscription`: one current subscription per tenant, plan, status,
  period start/end, and lifecycle timestamps. The retained `auto_renew` field
  is disabled because automatic M-Pesa charging is not supported. Signup sets
  `Tenant.trial_ends_at` and the subscription period to the same one-day end.
- `PlatformInvoice`: tenant/subscription, unique invoice number, period,
  amount/currency snapshot, due date, and lifecycle status.
- `PlatformPayment`: invoice, amount/currency, Daraja identifiers, unique
  checkout ID and receipt where present, raw callback payload, and verified
  payment timestamp. Do not subclass `TenantOwnedModel`; these are platform
  finance records.
- `PlatformBillingNotice`: idempotent email reminders and delivery status.

STK initiation creates a pending invoice/payment only. A success callback
must match the invoice amount and have an unused receipt; the payment stays in
verification until Daraja STK Query confirms the same checkout. Only that
transition can mark the invoice paid and activate/reactivate the tenant.
Invoice/payment transitions use transactions and row locks. Platform
subscription payments use a separate callback route and ledger while reusing
the platform Daraja credentials.

Signup creates the tenant, owner, and trial subscription in one transaction.
Expiry/reminder processing locks subscriptions, uses idempotent notice keys,
and never deletes tenant data. Migration 0019 seeds the trial plan and marks
pre-existing tenants `LEGACY` without changing their current tenant status;
platform staff must review and assign them a plan. Reversing the schema
migration is blocked once platform invoices or payments exist.

Stage 2 implements this lifecycle, tenant billing page, paid-plan management,
signup trial provisioning, subscription enforcement, worker processing, and
the token-protected external-scheduler fallback. The `auto_renew` field stays
disabled because automatic M-Pesa charging is unsupported. Focused PostgreSQL
regression results are recorded in `GAP_REPORT.md`.

Stage 3 adds the platform-only staff host, mandatory TOTP, audited read-only
tenant support access, and global/tenant feature flags. The `SHAREHOLDERS`
flag is enforced in navigation, Django routes, and DRF permissions.

For SUSPENDED tenants, preserve staff access to read-only records/exports and
billing/renewal pages. Customer portals should show a neutral unavailable page.
Block new purchases, voucher redemption, and new RADIUS authorizations;
preserve currently authenticated customer sessions until their existing
subscription/session expiry unless the owner chooses immediate disconnection.

### Migration and rollback

Use additive migrations for plan, subscription, invoice, payment, and notice
tables. Do not alter/delete customer payments or settlement history. Before
reversing migrations with financial rows, export and recover the ledger; the
migration refuses to reverse while invoices/payments exist. A live Daraja
sandbox transaction is still required before treating the provider integration
as externally verified.

## 2. Platform host, staff, and audited access (G2)

Route one exact configured host (proposed `admin.<base-domain>`) to a
platform-only URL tree before tenant resolution. All other hosts continue
through tenant resolution. Do not resolve platform staff as tenant
`SUPER_ADMIN`.

Use the existing auth `User` identity with a separate `PlatformStaff`
membership and platform-role/permission relation. Require active membership
and platform permission checks on every platform endpoint. Require 2FA for
platform staff before enabling financial or tenant-lifecycle actions.

Impersonation should not replace the staff user's identity. Implement an
audited, expiring tenant-access context with read-only-by-default enforcement,
reason, actor, target tenant, expiry, and start/stop audit records. Mutations
must remain denied unless a separately approved, explicit elevation is used.
Platform cross-tenant views should use named service functions that log access,
not an unscoped manager shortcut.

## 3. Feature flags (G3)

Use a global `FeatureFlag(key, default_enabled, description)` table and a
`TenantFeatureOverride(tenant, flag, enabled)` table with a unique
tenant/flag constraint. `SHAREHOLDERS` resolves to the tenant override when
present, otherwise the global default.

Provide one `feature_enabled(tenant, key)` helper and enforce it at every
surface: navigation/context, tenant view decorators, DRF permissions, and any
template tags. Disabled features return 404 from direct view/API requests.
Preserve shareholder records and prevent feature-specific code from running
when disabled. Add tests for default, override, navigation, URL, API, and
preserved data.

## 4. Navigation, design system, dashboard (G4/G5)

Keep the current shell and progressively map existing views into the requested
navigation groups; only link new pages when their real implementation exists.
Use role and feature-flag decisions in the same navigation helper as the
backend permission checks.

Before styling, confirm the WinePOS design source and allowed assets are
available locally; use text wordmark only until a LOGICISP logo is supplied.
Move current shell styles to shared tokens and implement light/dark palettes,
keyboard/touch/focus states, and reduced motion. Build the staff style guide
and reusable button loader in isolation before migrating existing buttons.

Complete dashboard cards using verified database/router data. Keep current
AJAX payment polling as a fallback; do not describe it as live router
telemetry. Add router health only after G6 has a trustworthy signal.

## 5. Router health and monitoring (G6)

Use three clearly separated signal sources:

1. RADIUS authorize/accounting timestamps for observed authentication traffic.
2. WireGuard peer last-handshake data collected by a small, read-only,
   root-owned helper on a timer. Map by router public key; the Django web
   process must not receive root privileges.
3. Optional router-initiated HTTPS health reports for uptime, CPU, memory, and
   counters, authenticated with a per-router rotating token and timestamp.

Only mark a router online when a recent verified signal exists; show the
signal and its age. Display per-router users/sessions and cumulative usage
separately. Never make a global "latest router" heartbeat stand in for all
routers.

The RouterOS health-report script and exact RouterOS fields are not specified
here: verify against official MikroTik documentation and a RouterOS CHR before
implementation. Do not paste an untested script into customer routers.

## 6. Realtime usage (G7)

Prefer Django Channels with Redis and ASGI for tenant-authenticated
server-pushed updates. Use tenant-qualified groups and authorize each
connection against the authenticated staff/customer and tenant. Keep JSON
polling as a fallback for unsupported networks. Configure the ASGI service,
Redis health/limits, and Nginx proxy timeouts/buffering for long-lived
connections; do not run long-lived streams on the current WSGI-only unit.

Record each RADIUS update transactionally, keyed by router plus stable
session identity (`Acct-Session-Id`, with `Acct-Unique-Session-Id` when
available). Treat counters as cumulative snapshots, not increments; compute
rate from successive counter/time samples, handle counter reset/wrap, and
publish both rate (bps) and cumulative bytes as separate values. Evaluate a
30-60 second interim interval with RouterOS CHR/FreeRADIUS load tests before
changing the current 300-second interval.

Adding Channels/Redis is justified only for this feature; no dependency is
added during this design stage.

## 7. Tenant portal builder (G8)

The first implementation adds tenant-owned draft and published snapshots for
welcome text, primary color, layout, payment instructions, terms, and a logo.
Tenant administrators and super administrators can save drafts, preview them
in the admin portal, and explicitly publish; the public customer page reads
only published values. Existing purchase, voucher, reconnect, and loyalty
flows remain in place. Logo uploads accept PNG, JPEG, or WEBP up to 2 MB and
4 megapixels, validate actual image content, re-encode to PNG, and use opaque
filenames.

Remaining work: extract components from the monolithic landing template and
verify in deployment that user media is served with `nosniff` and is not
exposed through Django's development `static.serve`. Do not allow arbitrary
HTML/template editing.

## 8. Payment hardening (G9)

The customer callback now checks expected amount and receipt uniqueness,
stores known callbacks as `VERIFYING`, and returns without granting access.
The worker confirms the same checkout with Daraja STK Query before changing
payment/subscription state and provisioning the saved device. The public
`payment_status` GET endpoint is read-only. Unknown callback payloads are
logged but not retained in a dedicated audit table; refund records and
audited refund processing remain future work.

Keep customer payment and platform subscription payment callbacks and ledgers
separate. Any Safaricom IP allowlist is defense in depth, not a substitute for
amount, receipt, and transaction validation.

## 9. Production readiness (G10)

- Run comprehensive tenant-boundary tests for all tenant views and DRF
  endpoints, plus worker/management-command scoping tests.
- Fail production startup/checks on placeholder or missing secret keys,
  encryption keys, database configuration, and invalid host/CSRF settings.
- Normalize `requirements.txt` to UTF-8 in the implementation stage.
- Add rate limits to login, signup/OTP, purchase/STK, voucher, and reconnect
  endpoints; keep them separate from tenant business limits.
- Define custom-domain onboarding for DNS/TLS/Nginx/`ALLOWED_HOSTS`.
- Add tested PostgreSQL/media backup and restore, monitoring/error reporting,
  and a current-HEAD secret scan in CI/pre-commit.
- Run deployment checks with actual production environment values; local
  `check --deploy` warnings are not evidence of production settings.

## Approved decisions

The user approved implementation in stages and selected:

1. Keep a one-day trial. Use short reminders (12 hours and 1 hour before trial
   expiry, then at expiry); paid subscriptions use the 3-day, 1-day, and
   expiry reminders.
2. Preserve customer sessions already paid for until their existing expiry.
   Suspension blocks new access and purchases.
3. Customer payments are collected by the platform; the platform records
   commission and settlement.
4. Use `admin.<platform-base-domain>` for the platform admin host and require
   2FA for platform staff.
5. Router health uses a read-only WireGuard helper plus authenticated router
   health reports. Verify scripts with official MikroTik documentation and a
   RouterOS CHR before release.
6. Use Django Channels with Redis/ASGI and retain polling as a fallback.
7. Portal uploads are raster-only, re-encoded, and limited to 2 MB.
8. The platform admin will create paid subscription plans and set their prices.
   Do not invent paid prices; only a zero-price one-day trial plan may be
   seeded for signup.
9. Existing tenants enter a grace/legacy review state, not silent suspension.

The Daraja production/sandbox integration still requires operator credentials
and a live sandbox transaction before being treated as externally verified.
