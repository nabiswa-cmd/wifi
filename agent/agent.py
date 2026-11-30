#!/usr/bin/env python3
"""
NABISWA WIFI on-site agent.

Runs on a small always-on machine on the SAME LAN as the MikroTik router
(a Raspberry Pi, an old laptop, a $5 VPS with a WireGuard tunnel into the
LAN   anything that can reach the router's API port). Django itself never
opens a socket to the router (the router is
behind NAT)   this script is the bridge:

  1. Polls  GET  /api/mikrotik/jobs/pending/   for queued work
  2. Executes each job against the router over the RouterOS API
     (port 8728 plaintext, or 8729 if MIKROTIK_USE_SSL=true)
  3. Reports the result back with POST /api/mikrotik/jobs/<id>/complete/
  4. Sends a heartbeat (with a live user/session snapshot) every cycle to
     POST /api/mikrotik/heartbeat/  so Django knows the agent   and by
     extension the router   is actually reachable (Section 36: never
     assume connected just because nothing has failed yet).

Config comes entirely from environment variables   copy .env.example to
.env and fill it in, or export the variables however your process
supervisor wants.

Requires: pip install -r agent/requirements.txt (librouteros + requests).
This file intentionally has ZERO Django imports   it must be runnable
on a bare Python 3 install on whatever box you point at the router.
"""
import json
import logging
import os
import sys
import time

import requests
from librouteros import connect as ros_connect
from librouteros.exceptions import LibRouterosError
from librouteros.query import Key

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # fine if python-dotenv isn't installed; env vars can be set another way

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
)
log = logging.getLogger('nabiswa-agent')

# --- Config -----------------------------------------------------------
ROUTER_HOST = os.environ['MIKROTIK_HOST']                    # e.g. 192.168.88.1
ROUTER_PORT = int(os.environ.get('MIKROTIK_PORT', '8728'))   # 8729 if MIKROTIK_USE_SSL=true
ROUTER_USER = os.environ['MIKROTIK_USERNAME']
ROUTER_PASSWORD = os.environ['MIKROTIK_PASSWORD']
ROUTER_USE_SSL = os.environ.get('MIKROTIK_USE_SSL', 'false').lower() == 'true'

DJANGO_BASE_URL = os.environ['DJANGO_BASE_URL'].rstrip('/')  # e.g. https://your-app.up.railway.app
AGENT_API_KEY = os.environ['MIKROTIK_AGENT_API_KEY']         # per-router token from the router setup page
ROUTER_ID = os.environ.get('MIKROTIK_ROUTER_ID', '').strip()
if ROUTER_ID and not ROUTER_ID.isdecimal():
    raise ValueError('MIKROTIK_ROUTER_ID must be the numeric router ID shown on the setup page')

# Only used as the backoff after an error now  the long-poll wait
# below is what governs how quickly a new job gets picked up.
POLL_INTERVAL = float(os.environ.get('AGENT_POLL_INTERVAL', '5'))
LONG_POLL_WAIT = float(os.environ.get('AGENT_LONG_POLL_WAIT', '8'))
HTTP_TIMEOUT = float(os.environ.get('AGENT_HTTP_TIMEOUT', LONG_POLL_WAIT + 10))

HEADERS = {'Authorization': f'Bearer {AGENT_API_KEY}', 'Content-Type': 'application/json'}
if ROUTER_ID:
    HEADERS['X-MikroTik-Router-ID'] = ROUTER_ID

# FUP monitoring: how often to read per-device byte counters from the router. This is ONE
# read-only print of the (tiny) hotspot host table per interval, piggybacked on the heartbeat
# that is already being sent. Set AGENT_USAGE_INTERVAL=0 to switch usage reporting off.
USAGE_INTERVAL = float(os.environ.get('AGENT_USAGE_INTERVAL', '60'))
_last_usage_read = 0.0
_warned_no_counters = False


# --- RouterOS helpers ---------------------------------------------------
def connect_router():
    kwargs = {
        'host': ROUTER_HOST,
        'username': ROUTER_USER,
        'password': ROUTER_PASSWORD,
        'port': ROUTER_PORT,
    }
    if ROUTER_USE_SSL:
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        kwargs['ssl_wrapper'] = ctx.wrap_socket
    return ros_connect(**kwargs)


def _hotspot_users(api):
    return api.path('ip', 'hotspot', 'user')


def _hotspot_active(api):
    return api.path('ip', 'hotspot', 'active')

def _pppoe_secrets(api):
    return api.path('ppp', 'secret')


def _pppoe_active(api):
    return api.path('ppp', 'active')


def _find_user_id(api, username):
    for row in _hotspot_users(api):
        if row.get('name') == username:
            return row.get('.id')
    return None


def _find_active_ids(api, username):
    return [row.get('.id') for row in _hotspot_active(api) if row.get('user') == username]


def _find_pppoe_secret_id(api, username):
    for row in _pppoe_secrets(api):
        if row.get('name') == username:
            return row.get('.id')
    return None


def _find_pppoe_active_ids(api, username):
    return [row.get('.id') for row in _pppoe_active(api) if row.get('name') == username]


# --- Job execution -------------------------------------------------------
def run_job(api, job):
    job_type = job['job_type']
    payload = job['payload']

    if job_type == 'CREATE_PPPOE_SECRET':
        secrets = _pppoe_secrets(api)
        username = payload['username']
        fields = {
            'password': payload['password'],
            'profile': payload['profile_name'],
            'service': 'pppoe',
            'disabled': 'no',
        }
        existing = _find_pppoe_secret_id(api, username)
        if existing:
            secrets.update(**{'.id': existing, **fields})
        else:
            secrets.add(name=username, **fields)
        return 'created/updated PPPoE subscriber'

    if job_type == 'DISABLE_PPPOE_SECRET':
        secrets = _pppoe_secrets(api)
        secret_id = _find_pppoe_secret_id(api, payload['username'])
        if not secret_id:
            raise LookupError(f"no PPPoE secret named {payload['username']!r}")
        secrets.update(**{'.id': secret_id, 'disabled': 'yes'})
        for active_id in _find_pppoe_active_ids(api, payload['username']):
            _pppoe_active(api).remove(active_id)
        return 'disabled PPPoE subscriber'

    if job_type == 'ACTIVATE_PPPOE_SECRET':
        secret_id = _find_pppoe_secret_id(api, payload['username'])
        if not secret_id:
            raise LookupError(f"no PPPoE secret named {payload['username']!r}")
        _pppoe_secrets(api).update(**{'.id': secret_id, 'disabled': 'no'})
        return 'activated PPPoE subscriber'

    if job_type == 'DELETE_PPPOE_SECRET':
        secrets = _pppoe_secrets(api)
        secret_id = _find_pppoe_secret_id(api, payload['username'])
        if secret_id:
            secrets.remove(secret_id)
        for active_id in _find_pppoe_active_ids(api, payload['username']):
            _pppoe_active(api).remove(active_id)
        return 'deleted PPPoE subscriber'

    if job_type == 'DISCONNECT_PPPOE_USER':
        active_api = _pppoe_active(api)
        active_ids = _find_pppoe_active_ids(api, payload['username'])
        for active_id in active_ids:
            active_api.remove(active_id)
        return f'disconnected {len(active_ids)} PPPoE session(s)'

    users = _hotspot_users(api)
    active = _hotspot_active(api)

    if job_type == 'CREATE_USER':
        mac = payload.get('mac_address', '')
        existing = _find_user_id(api, payload['username'])
        if existing:
            users.update(**{'.id': existing, 'password': payload['password'],
                             'profile': payload['profile_name'], 'disabled': 'no',
                             'mac-address': mac})
        else:
            users.add(name=payload['username'], password=payload['password'],
                      profile=payload['profile_name'], **({'mac-address': mac} if mac else {}))
        return 'created/updated'

    if job_type == 'DISCONNECT_USER':
        ids = _find_active_ids(api, payload['username'])
        for aid in ids:
            active.remove(aid)
        return f'disconnected {len(ids)} active session(s)'

    if job_type == 'DISABLE_USER':
        uid = _find_user_id(api, payload['username'])
        if not uid:
            raise LookupError(f"no hotspot user named {payload['username']!r}")
        users.update(**{'.id': uid, 'disabled': 'yes'})
        for aid in _find_active_ids(api, payload['username']):
            active.remove(aid)
        return 'disabled'

    if job_type == 'ACTIVATE_USER':
        uid = _find_user_id(api, payload['username'])
        if not uid:
            raise LookupError(f"no hotspot user named {payload['username']!r}")
        users.update(**{'.id': uid, 'disabled': 'no'})
        return 'activated'

    if job_type == 'DELETE_USER':
        uid = _find_user_id(api, payload['username'])
        if uid:
            users.remove(uid)
        for aid in _find_active_ids(api, payload['username']):
            active.remove(aid)
        return 'deleted'

    if job_type == 'UPDATE_USER':
        uid = _find_user_id(api, payload['username'])
        if not uid:
            raise LookupError(f"no hotspot user named {payload['username']!r}")
        fields = {k: str(v) for k, v in payload.get('fields', {}).items()}
        users.update(**{'.id': uid, **fields})
        return 'updated'

    if job_type == 'SET_BANDWIDTH':
        uid = _find_user_id(api, payload['username'])
        if not uid:
            raise LookupError(f"no hotspot user named {payload['username']!r}")
        users.update(**{'.id': uid, 'limit-bytes-total': '0', 'rate-limit': payload['rate_limit']})
        return 'bandwidth set'

    if job_type == 'BYPASS_MAC':
        bindings = api.path('ip', 'hotspot', 'ip-binding')
        mac = payload['mac_address']
        mac_key = Key('mac-address')
        existing = next(iter(bindings.select(mac_key, Key('.id')).where(mac_key == mac)), None)
        if existing:
            bindings.update(**{'.id': existing['.id'], 'type': 'bypassed',
                                'comment': payload.get('comment', '')})
        else:
            bindings.add(**{'mac-address': mac, 'type': 'bypassed',
                             'comment': payload.get('comment', '')})
        return f'{mac} bypassed   online immediately'

    if job_type == 'UNBYPASS_MAC':
        bindings = api.path('ip', 'hotspot', 'ip-binding')
        mac = payload['mac_address']
        removed = 0
        for row in list(bindings):
            if row.get('mac-address') == mac:
                bindings.remove(row['.id'])
                removed += 1
        return f'removed {removed} binding(s) for {mac}'

    if job_type == 'SET_SESSION_TIMEOUT':
        uid = _find_user_id(api, payload['username'])
        if not uid:
            raise LookupError(f"no hotspot user named {payload['username']!r}")
        users.update(**{'.id': uid, 'session-timeout': payload['timeout']})
        return 'session timeout set'

    raise ValueError(f'unknown job_type {job_type!r}')


# --- Django HTTP helpers --------------------------------------------------
def fetch_pending_jobs():
    # wait= must stay comfortably under HTTP_TIMEOUT or every long-poll
    # cycle looks like a timed-out request rather than "no jobs right now".
    resp = requests.get(f'{DJANGO_BASE_URL}/api/mikrotik/jobs/pending/',
                         params={'wait': LONG_POLL_WAIT},
                         headers=HEADERS, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get('jobs', [])


def report_job(job_id, status, detail=''):
    requests.post(f'{DJANGO_BASE_URL}/api/mikrotik/jobs/{job_id}/complete/',
                   headers=HEADERS, timeout=HTTP_TIMEOUT,
                   data=json.dumps({'status': status, 'detail': detail}))


def read_host_usage(api):
    """
    Per-device running byte counters from /ip/hotspot/host (read-only; includes devices let in by
    ip-binding bypass, which never appear under /ip/hotspot/active). bytes-in is traffic received
    FROM the device (its upload); bytes-out is what was sent TO it (its download).
    """
    global _warned_no_counters
    rows = []
    for r in api.path('ip', 'hotspot', 'host'):
        mac = r.get('mac-address')
        if mac and r.get('bytes-in') is not None and r.get('bytes-out') is not None:
            rows.append({'mac_address': mac, 'bytes_in': r.get('bytes-in'), 'bytes_out': r.get('bytes-out')})
    if not rows and not _warned_no_counters:
        _warned_no_counters = True
        log.warning('Hotspot host table returned no byte counters; FUP usage will stay empty. '
                    'Check "/ip hotspot host print detail" on the router.')
    return rows


def send_heartbeat(api):
    global _last_usage_read
    active_users, active_sessions = [], []
    host_usage = None
    try:
        active_users = [
            {'username': r.get('name'), 'disabled': r.get('disabled')}
            for r in _hotspot_users(api)
        ]
        active_sessions = [
            {
                'username': r.get('user'),
                'address': r.get('address'),
                'mac_address': r.get('mac-address'),
                'uptime': r.get('uptime'),
                'bytes_in': r.get('bytes-in'),
                'bytes_out': r.get('bytes-out'),
                'service_type': 'HOTSPOT',
            }
            for r in _hotspot_active(api)
        ]
    except LibRouterosError as exc:
        log.warning('Could not read router state for heartbeat snapshot: %s', exc)

    try:
        pppoe_sessions = [
            {
                'username': r.get('name'),
                'address': r.get('address'),
                'uptime': r.get('uptime'),
                'bytes_in': r.get('bytes-in'),
                'bytes_out': r.get('bytes-out'),
                'service_type': 'PPPOE',
            }
            for r in _pppoe_active(api)
        ]
        active_sessions.extend(pppoe_sessions)
    except LibRouterosError as exc:
        log.warning('Could not read PPPoE active sessions for heartbeat: %s', exc)

    user_usage = [
        {'username': row['username'], 'bytes_in': row['bytes_in'], 'bytes_out': row['bytes_out']}
        for row in active_sessions
        if row.get('service_type') == 'PPPOE'
        and row.get('username') is not None
        and row.get('bytes_in') is not None
        and row.get('bytes_out') is not None
    ]
    if USAGE_INTERVAL > 0 and time.monotonic() - _last_usage_read >= USAGE_INTERVAL:
        try:
            host_usage = read_host_usage(api)
            _last_usage_read = time.monotonic()
        except LibRouterosError as exc:
            log.warning('Could not read hotspot host counters (FUP): %s', exc)

    payload = {'active_users': active_users, 'active_sessions': active_sessions}
    if user_usage:
        payload['user_usage'] = user_usage
    if host_usage is not None:
        payload['host_usage'] = host_usage

    try:
        requests.post(
            f'{DJANGO_BASE_URL}/api/mikrotik/heartbeat/',
            headers=HEADERS, timeout=HTTP_TIMEOUT,
            data=json.dumps(payload),
        )
    except requests.RequestException as exc:
        log.warning('Heartbeat POST to Django failed: %s', exc)


# --- Main loop -------------------------------------------------------------
def main():
    log.info('Starting NABISWA WIFI agent   router %s:%s, django %s',
              ROUTER_HOST, ROUTER_PORT, DJANGO_BASE_URL)
    api = None
    while True:
        try:
            if api is None:
                api = connect_router()
                log.info('Connected to router.')

            send_heartbeat(api)

            for job in fetch_pending_jobs():
                job_id = job['id']
                try:
                    detail = run_job(api, job)
                    report_job(job_id, 'DONE', detail)
                    log.info('Job %s (%s): %s', job_id, job['job_type'], detail)
                except (LibRouterosError, LookupError, ValueError) as exc:
                    report_job(job_id, 'FAILED', str(exc))
                    log.error('Job %s (%s) failed: %s', job_id, job['job_type'], exc)

        except (LibRouterosError, OSError) as exc:
            log.error('Router connection problem, will retry: %s', exc)
            api = None
            time.sleep(POLL_INTERVAL)  # back off only on real errors
        except requests.RequestException as exc:
            log.error('Could not reach Django, will retry: %s', exc)
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            log.info('Shutting down.')
            sys.exit(0)
        # No sleep on the success path  fetch_pending_jobs() itself already
        # blocked for up to LONG_POLL_WAIT seconds (or returned instantly
        # because a job was already waiting), so looping straight back is
        # what makes this near-real-time instead of a fixed 5s cadence.


if __name__ == '__main__':
    main()
