# LOGIC ISP User Manual

Applies to: master at commit `e208dac` (298 automated tests pass on this commit).
Audience: platform operator, ISP owners and staff, and end customers.

Items marked **(not verified)** are described by the code or docs but have not been exercised against real Safaricom, RouterOS, WireGuard or FreeRADIUS in this review.

## 1. What the system is

LOGIC ISP is a multi-tenant billing and operations platform for Wi-Fi and ISP businesses. One installation serves many ISPs ("tenants"). Each tenant has its own customers, packages, payments, vouchers, routers and staff, reached on its own address, for example `https://tenant-slug.example.com/`.

Three kinds of people use it:

| Who | Where they work | What they do |
|---|---|---|
| Platform operator | `https://admin.example.com/login/` | Creates and oversees tenants, feature flags, audit, platform billing |
| ISP owner / staff | `https://tenant-slug.example.com/admin-portal/` | Run the business: customers, packages, payments, routers, vouchers |
| End customer | `https://tenant-slug.example.com/` (the Wi-Fi portal) | Buys a package and gets online |

## 2. Platform operator guide

### 2.1 Sign in with two-step verification
1. Open `https://admin.example.com/login/` and sign in with the account that was given platform access.
2. First time only: scan the setup key in an authenticator app and enter the six-digit code to verify it.
3. Every later sign-in asks for the current six-digit code. If a staff member loses their authenticator, the server administrator resets it (see Setup Manual, section 10).

### 2.2 Tenants
- **Tenants** lists every tenant with domain, status and created date, with search.
- Statuses: **Trial**, **Active**, **Suspended**, **Closed**.
- Open a tenant to see its details. **Support access** is time-limited (30 minutes) and read-only; it shows aggregate counts only (customers, packages, payments, routers). You must give a reason; starting and ending access is recorded in the audit log. Use **Stop access** when finished.

### 2.3 Feature flags
**Features** lists each flag with a global default and per-tenant overrides. A tenant override beats the global default; unknown flags are off. `SHAREHOLDERS` is off by default. To show shareholder earnings, distributable profit, and withdrawal pages for a tenant, enable its `SHAREHOLDERS` override.

### 2.4 Audit
**Audit** lists platform-level events (support access, flag changes, and similar).

### 2.5 Things done in Django Admin
Open `https://admin.example.com/django-admin/` after verifying your authenticator. Operators use it for:
- platform-level tenant provisioning and assigning the initial tenant owner,
- **Billing > Platform plans** (monthly plans) and **Billing > Tenant subscriptions** (assigning a plan to a tenant, especially migrated "Legacy review" tenants),
- per-tenant Daraja credentials (saved encrypted; currently kept for later use, customer payments still collect into the shared platform account),
- the platform commission rate per tenant (default 5%),
- recording a manual settlement transfer against a tenant's balance after you have paid it. Automated B2C payouts are not enabled,
- company-level shareholder and ownership records. Tenant staff and shareholders cannot add or change shareholder records.

Tenant owners manage their staff, customer packages, router profiles, and loyalty programme from their own **Admin Portal**.

## 3. ISP owner and staff guide

### 3.1 Sign up (new ISP)
1. Go to `https://example.com/` to see the LOGIC ISP public home page, then choose **Get started** (or open `https://example.com/signup/`).
2. Enter your name, email and a password, or choose **Continue with Google**. The business name is optional and can be added later in **Customer Portal**.
3. Enter the verification code emailed to you. A tenant is created with a **one-day free trial** and you become its Admin. You land on `https://tenant-slug.example.com/admin-portal/`.
4. Before the trial ends, open **Platform Subscription** and renew.

### 3.2 Roles
| Role | Typical use | Notable access |
|---|---|---|
| Super Admin | Tenant owner | Tenant operations, staff access, packages, routers and loyalty controls. Company-only functions remain reserved for the platform company owner. |
| Admin | Manager | Team access, Router Setup, Customer Portal, Settlement Details, Platform Subscription, packages, loyalty and day-to-day pages |
| Operator, Support, Finance | Staff | Day-to-day pages; exact limits follow the role's permissions |
| Shareholder | Investor | Only if the `SHAREHOLDERS` feature is enabled for the tenant: Revenue, My Transactions, Customer Feedback |

The menu only shows what your role may use. Staff are logged out automatically after one hour of inactivity.

### 3.3 Menu guide

**Overview**
- **Dashboard**: headline figures and recent activity. The live usage panel updates without a page refresh when the live service (Redis) is running.
- **Platform Subscription** (Admin and above): your plan with LOGIC ISP, invoices and renewal. Renewal is by M-Pesa STK prompt for whole-number KES plans.
- **Team access** (Admin and above): invite staff by email, assign tenant roles, and disable or restore their access. Invitations for new accounts include a one-time password setup link. Shareholder and platform-company roles cannot be assigned here.

**Customers & billing**
- **Payments**: all customer payments and their status (Pending, Success, Failed, Cancelled, Timeout, Refunded). A payment is only Success after the system has verified it with Safaricom, so a freshly paid customer may wait a few seconds.
- **Customers**: customer list and details.
- **Settlement Details** (Admin and above): where your share of collections is paid (M-Pesa, bank or other). Stored encrypted. The platform operator sends transfers manually and records them.
- **Subscriptions**: each customer's current package, expiry and status. You can **add time** to a subscription (subject to a daily allowance; more can be requested and approved by the Super Admin, see **Time Adjustments Log**).

**Network operations**
- **Connections**: who is connected now; you can connect or disconnect a subscription.
- **Router Setup** (Admin and above): add routers and generate their configuration (section 4).
- **Customer Portal** (Admin and above): customise the page customers see (section 5).
- **Packages** (Admin and above): create customer packages, set their price and access period, and register the matching Hotspot or PPP profile from an active router. The profile must already exist on the MikroTik; registering it here maps packages to that profile for access provisioning.
- **Usage & FUP**: fair-usage monitoring. It warns; it does not throttle or disconnect.
- **Loyalty**: view points and balances, and (Admin and above) configure earning rules, expiry, rebate limits, and customer rewards.
- **SMS** (Admin and above): send text messages to your own customers (section 3.6).
- **Time Adjustments Log**, **Vouchers**.

**Company (platform company owner only)**: Finance, Withdrawal Requests, Time Requests, Voucher Approvals, Send Email, and shareholder records.

**Support**: Customer Feedback from the portal's feedback box (shown to Super Admin and, if enabled, Shareholders).

### 3.4 Vouchers
1. A Super Admin, or a Shareholder where enabled, requests a batch: package, quantity, optional expiry.
2. Codes do not exist until the Super Admin approves the batch under **Voucher Approvals**. Rejected or pending batches can never be redeemed.
3. Customers redeem a code with their phone number on the portal.

### 3.5 Renewal reminders from LOGIC ISP
Admins and Super Admins with an email address on their account automatically receive emails about the platform subscription: 3 days before it ends, 1 day before it ends, and when it expires. During the one-day trial the emails arrive 12 hours and 1 hour before it ends. Each reminder is sent once.

### 3.6 Sending SMS to your customers
1. Open **SMS** in the menu (Admin and Super Admin only).
2. If SMS is inactive, enter the tenant's M-Pesa number and pay the platform-set daily activation price. The 24-hour access window starts only after Safaricom confirms the payment.
3. Choose who receives it: all customers, customers with an active package, packages expiring within 24 hours, customers whose package has expired, or specific phone numbers you type in.
4. Type the message. Your business name is added to the start automatically and counts towards the length (up to 459 characters in total; one text segment is 160 characters, longer messages use 153 per segment).
5. Press **Queue message**. Delivery starts within about a minute. Open the message from **Recent messages** to see each number's status.

Good to know:
- "Accepted by provider" means the SMS provider took the message. It does not guarantee the phone received it.
- There is a daily limit per business (default 2,000 recipients in 24 hours) and a limit per message (default 1,000). Blocked customers are skipped.
- SMS stops while your platform subscription is inactive.
- SMS sending is also disabled when the 24-hour activation expires. Activate it again to continue sending.
- Only send messages your customers expect (service notices, expiry reminders) or have agreed to receive. You are responsible for the content you send.
- If the page says SMS is not set up, the platform operator has not yet added the SMS provider details.

### 3.7 Helping a customer who paid but is not online
Ask for their M-Pesa confirmation code. They can paste it (or the whole SMS) into **Reconnect** on the portal. Check **Payments** for the status. If the payment is still Pending, wait for verification; do not let them pay again.

## 4. Adding and setting up a router

You need the platform operator to have finished the VPN/RADIUS side first (Setup Manual, section 6). Otherwise choose the legacy agent.

1. Connect with Winbox, open **New Terminal**, run `/interface print` to see the real WAN and LAN interface names, and back up first: `/export file=before-logic-setup`.
2. In **Router Setup** choose **Add router**. Keep **Central RADIUS** selected (recommended). Choose RouterOS 7 (RouterOS 6 needs a separately configured L2TP/IPsec server) and Hotspot, PPPoE or both.
3. Fill in WAN and LAN interfaces (they must differ), LAN address, DHCP range, DNS and, for PPPoE, the pool and local address. Save.
4. Review the generated **RouterOS setup preview**. It does not erase the router, but its `add` commands can clash with existing settings, so read it before pasting into Winbox Terminal. The app never applies commands by itself.
5. For Hotspot, download the tenant-specific **login.html**, back up the router's existing `hotspot/login.html`, then upload and replace it through Winbox **Files**.
6. Check **Central RADIUS connection**: it must say **Connected** and show recent activity. Status updates only when the router actually sends login/accounting traffic, so test with a real customer login. Do not sell access until a real login succeeds.

Legacy agent (only for routers that cannot use the VPN): choose **Legacy on-site agent**, download the agent package, copy the one-time settings shown (the token is displayed once; only its hash is stored), fill in the router API password, and run the agent on a computer on the router's LAN. Keep it running. Use **Rotate agent token** if it leaks.

Known limit: when access is stopped early, an already logged-in RADIUS session may stay online until its granted timeout, because disconnect (CoA) is not configured.

## 5. Customising the customer portal
Under **Customer Portal** edit the business name, welcome message, payment instructions, terms, support phone/email/info, primary colour (six-digit hex such as `#0B5D58`), layout, logo (PNG, JPEG or WEBP, up to 2 MB), and separate light-mode and dark-mode portal backgrounds (PNG, JPEG or WEBP, up to 5 MB each). The draft preview follows the selected theme. The business name uses a script style, and the published support phone appears in the portal footer and floating call button. Changes stay **drafts** until you publish; customers keep seeing the last published version.

## 6. End-customer guide (what you can tell customers)
1. Connect to the Wi-Fi; the portal opens (or visit it in a browser).
2. Choose a package, enter your M-Pesa number, tap **Pay**.
3. Approve the prompt on your phone and enter your PIN.
4. Wait for **Payment received**; you are connected automatically.
5. Problem? Use **Already paid, or have a voucher? Click here to reconnect** and paste your M-Pesa code, or enter a voucher code with your phone number.
6. One payment covers one device. Buying again while a package is active extends the same subscription (EXTEND rule).

## 7. Suspension and renewal
A tenant is suspended when its trial or paid period ends without renewal. Then:
- **The customer portal is switched off.** Customers see a neutral "Service temporarily unavailable" notice and cannot pay, buy a package, redeem a voucher or reconnect by code. Staff other than Admins cannot use the portal; Admins and Super Admins can still view key pages and renew under **Platform Subscription**.
- **Customers who already paid keep their internet** until their own package expires. They cannot renew or buy again, because the portal is off. Once their package ends they are disconnected. (The operator can change this to cut everyone off immediately; see the Setup Manual.)
- **A payment already in progress when the suspension happens is still recorded** so the customer is not charged for nothing.
- **Data is never deleted.** SMS sending is also paused.
- Renewing under **Platform Subscription** reopens the portal.

## 8. Troubleshooting
| Symptom | Likely cause and action |
|---|---|
| Payment stays Pending | Verification runs in the background worker. Ask the operator to check the worker service is running |
| Customer paid, not online | Reconnect with M-Pesa code; check router status and that the setup login.html was uploaded |
| Router shows Not connected | Tunnel up is not enough; RADIUS status needs real login traffic. Operator checks `wg show` and FreeRADIUS logs |
| Menu item missing | Your role does not allow it, or the tenant's feature flag is off |
| Logged out unexpectedly | One-hour idle timeout |
| Cannot enrol authenticator | Operator resets platform MFA (Setup Manual, section 10) |
