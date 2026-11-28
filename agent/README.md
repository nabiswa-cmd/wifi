# LOGIC ISP legacy MikroTik agent

> **This guide is only for the optional legacy on-site agent.** New router
> setups should use central RADIUS; that path requires no computer on the
> router's LAN and no agent installation. Configure the VPS services first
> using the central RADIUS prerequisites in [DEPLOY.md](../DEPLOY.md), then
> select **Central RADIUS** on the tenant router setup page and paste the
> generated commands in Winbox. Follow the rest of this guide only if you
> explicitly select the legacy agent backend.

The on-site agent runs on a computer that can reach one MikroTik router over
the LAN. It polls the Django API for jobs, runs those jobs against its
configured router, reports results, and sends router status and usage
heartbeats. Each agent is tied to one router and one tenant.

## 1. Add and configure the router

Sign in to the business admin portal and open **MikroTik Routers**. Add the
router, enter its API connection details, and complete the network form:

- Select RouterOS 6 or 7 and Hotspot, PPPoE, or both.
- Enter the actual WAN and LAN interface names from `/interface print`.
- Choose WAN addressing, LAN addressing, DHCP range, and DNS servers.
- Review the generated commands and confirm they suit the router's existing
  configuration.

The setup screen only generates a preview; it does not connect to or configure
the router. Back up first with `/export file=before-logic-setup`. The preview
does not factory-reset or erase anything, but it creates RouterOS resources
that may conflict with an existing setup. Do not paste it without reviewing it.

The preview creates the network and requested Hotspot/PPPoE server resources
and restricts the RouterOS API service to the configured LAN subnet. It does
not create router users. Create a dedicated RouterOS user with the
`read`, `write`, and `api` policies, and configure a strong password. The
agent only needs to read router state and manage hotspot/PPPoE subscriber
records; it does not need router-user management rights. Keep the router API
reachable from the agent host on the selected API port.

The PPPoE option sets up the RouterOS PPPoE server and address pool. To sell
PPPoE packages, add a MikroTik profile with service type **PPPoE** and the
exact existing RouterOS PPP profile name, then assign that mapping to each
PPPoE package. The package profile's router must have PPPoE enabled in its
setup. Successful payments and vouchers queue subscriber secrets for this
router's agent; credentials are shown to the customer only after the agent
reports that secret was created.

Keep `MIKROTIK_CREDENTIALS_KEY` (or `DJANGO_SECRET_KEY` when the former is
unset) stable and identical across every web/worker instance. It derives
subscriber passwords; changing it changes the password for every existing
PPPoE account. Configure a dedicated router API account with permissions
sufficient to read and write PPP secrets and read/remove active PPP sessions.

## 2. Install one agent per router

On a computer on that router's LAN:

```bash
git clone <your-repo-url> logic-isp
cd logic-isp/agent
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
python agent.py
```

On a Windows computer, use PowerShell from the supplied `agent` folder:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
.\.venv\Scripts\python.exe agent.py
```

Keep the process running during service hours. For unattended restart after
reboot, configure Windows Task Scheduler to run
`.\.venv\Scripts\python.exe agent.py` at startup, with the working directory
set to the agent folder and the account that can read its `.env` file.

Set the router host, API username/password, API port, and SSL choice in `.env`.
Use the tenant-specific Django base URL. Copy `MIKROTIK_ROUTER_ID` and the
one-time `MIKROTIK_AGENT_API_KEY` from the router setup page into the agent's
private `.env`. Never commit or share this file. The raw per-router token is
only shown when the router is created or its token is rotated; rotate it in the
portal if it is lost or exposed, then restart the agent.

The agent needs outbound HTTPS access to Django and LAN access to the
configured router API. Do not expose the router API to the public internet.

For a machine that should restart automatically, install the included
`nabiswa-agent.service` systemd unit. Update its `WorkingDirectory`,
`ExecStart`, `EnvironmentFile`, and `User` values for the install paths and
account on that machine, then install and enable it:

```bash
sudo cp nabiswa-agent.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nabiswa-agent
sudo journalctl -u nabiswa-agent -f
```

## 3. Check connectivity

After starting the agent, check the router's status and heartbeat time in the
admin router list. A successful heartbeat verifies the agent-to-Django link
and that the agent can read router state; job completion reflects the result
reported by the agent.

Troubleshooting:

- **Unauthorized**: confirm the router ID and token match; rotate the token if
  needed and restart that router's agent.
- **No heartbeat**: check the service is running, the tenant-specific base URL
  is correct, and outbound HTTPS is available.
- **Router connection problem**: check the host, API port, SSL mode, API
  service, user permissions, and LAN reachability from the agent.
- **Jobs remain pending**: check the heartbeat for the same router and confirm
  that its agent is running.
- **PPPoE account is not ready**: check the package's PPPoE profile mapping,
  router setup service mode, and the router agent's reported job failure.

The old shared `MIKROTIK_AGENT_API_KEY` setting is supported only for a
single-tenant, single-active-router installation. Use a distinct router token
for every agent, especially in a multi-tenant deployment.
