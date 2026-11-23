"""
Explain why a paid customer's device is (or is not) being let in by RADIUS.

    python manage.py diagnose_hotspot_mac --mac 82:97:22:D1:23:56
    python manage.py diagnose_hotspot_mac --mac 82:97:22:D1:23:56 --router-id 3

It is READ-ONLY: the final "would RADIUS accept this device?" check runs inside a
transaction that is always rolled back, so nothing is created or changed.
"""
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.billing.models import Payment, Subscription
from apps.mikrotik.models import MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter
from apps.mikrotik.radius import authorize_radius_user
from apps.tenants.models import Tenant


class _Rollback(Exception):
    pass


def canonical_mac(raw):
    compact = re.sub(r'[^0-9A-Fa-f]', '', raw or '')
    if len(compact) != 12:
        raise CommandError('Enter a full MAC address such as 82:97:22:D1:23:56.')
    return ':'.join(compact[i:i + 2] for i in range(0, 12, 2)).upper()


def is_randomized(mac):
    # Bit 1 of the first octet marks a locally administered (private/randomised) address.
    return bool(int(mac[:2], 16) & 0x02)


class Command(BaseCommand):
    help = 'Read-only: explain why a device MAC is or is not accepted by hotspot RADIUS.'

    def add_arguments(self, parser):
        parser.add_argument('--mac', required=True)
        parser.add_argument('--router-id', type=int, default=None)

    def handle(self, *args, **options):
        mac = canonical_mac(options['mac'])
        routers = MikroTikRouter._base_manager.select_related('tenant')
        if options['router_id']:
            routers = routers.filter(pk=options['router_id'])
        else:
            routers = routers.filter(is_active=True)
        routers = list(routers.order_by('pk'))
        if not routers:
            raise CommandError('No matching active router found.')

        self.say(f'Device {mac}')
        if is_randomized(mac):
            self.say(
                '  NOTE: this is a locally administered (private / randomised) MAC. Phones that use '
                '"Private Wi-Fi address" can present a different MAC from the one that was paid for.'
            )
        for router in routers:
            self.check_router(router, mac)

    def say(self, text=''):
        self.stdout.write(text)

    def flag(self, ok, text):
        self.say(f'  [{"OK " if ok else "FAIL"}] {text}')
        return ok

    def check_router(self, router, mac):
        tenant = router.tenant
        now = timezone.now()
        self.say()
        self.say(f'Router #{router.pk} "{router.name}" (business: {tenant.slug}, status: {tenant.status})')
        problems = []

        setup = getattr(router, 'setup', None)
        backend = setup.access_backend if setup else 'none'
        if not self.flag(backend == 'RADIUS', f'access backend is {backend} (must be RADIUS for hotspot RADIUS login)'):
            problems.append('Router is not set up for central RADIUS.')
        if not self.flag(bool(router.radius_hotspot_password), 'hotspot MAC-login password is set on the router record'):
            problems.append('The router has no hotspot password; regenerate its setup and re-apply it.')
        if router.last_radius_activity_at:
            age = int((now - router.last_radius_activity_at).total_seconds())
            self.flag(age < 420, f'last RADIUS request from this router was {age}s ago')
        else:
            self.flag(False, 'no RADIUS request has ever been received from this router')
            problems.append('RADIUS requests from the router never arrive (VPN, firewall or FreeRADIUS side).')
        if tenant.status != Tenant.Status.ACTIVE and tenant.status != Tenant.Status.TRIAL:
            self.say(f'  [INFO] business is {tenant.status}; paid customers are still served until their package ends.')

        subs = list(
            Subscription._base_manager.filter(tenant_id=router.tenant_id, mikrotik_username=mac)
            .select_related('package__mikrotik_profile__router').order_by('-expiry_time')[:5]
        )
        self.say(f'  Subscriptions recorded for this MAC: {len(subs)}')
        entitled = None
        for sub in subs:
            profile = sub.package.mikrotik_profile
            where = 'NO ROUTER PROFILE' if profile is None else (
                f'profile "{profile.profile_name}" on router #{profile.router_id} ({profile.service_type})'
            )
            live = sub.status == Subscription.Status.ACTIVE and sub.expiry_time > now
            self.say(f'    sub #{sub.pk}: {sub.status}, expires {sub.expiry_time:%Y-%m-%d %H:%M}, '
                     f'package "{sub.package.name}", {where}, {"LIVE" if live else "not live"}')
            if live and entitled is None:
                entitled = sub
                if profile is None:
                    problems.append(f'Package "{sub.package.name}" is not linked to any router profile.')
                elif profile.router_id != router.pk:
                    problems.append(f'Package "{sub.package.name}" is linked to router #{profile.router_id}, not this router.')
                elif profile.service_type != MikroTikProfile.ServiceType.HOTSPOT:
                    problems.append(f'Package "{sub.package.name}" is a PPPoE package, not Hotspot.')
        if not subs:
            self.flag(False, 'no subscription has this MAC (device identity never recorded, or the MAC changed)')
            others = Subscription._base_manager.filter(
                tenant_id=router.tenant_id, status=Subscription.Status.ACTIVE, expiry_time__gt=now,
            ).exclude(mikrotik_username='').count()
            self.say(f'    ({others} other live subscription(s) in this business are bound to different MACs.)')
            problems.append(
                'No paid subscription is bound to this MAC. If the customer paid, their phone probably '
                'presented a different MAC; have them use "Already paid? Reconnect" with the M-Pesa code '
                'from this device, or turn off "Private Wi-Fi address" for this network.'
            )
        elif entitled is None:
            problems.append('Every subscription for this MAC has expired or is not active.')

        payments = list(Payment._base_manager.filter(tenant_id=router.tenant_id, mac_address=mac).order_by('-created_at')[:3])
        for pay in payments:
            self.say(f'    payment #{pay.pk}: {pay.status}, receipt {pay.mpesa_receipt_number or "-"}, '
                     f'phone ...{pay.phone_number[-3:]}, {pay.created_at:%Y-%m-%d %H:%M}')
        if not payments:
            self.say('    no payment was ever made from this MAC')

        account = MikroTikRadiusAccount._base_manager.filter(
            router=router, service_type=MikroTikRadiusAccount.ServiceType.HOTSPOT, username=mac,
        ).first()
        if account:
            self.flag(account.is_enabled and account.expires_at > now,
                      f'RADIUS account exists (enabled={account.is_enabled}, expires {account.expires_at:%Y-%m-%d %H:%M})')
        else:
            self.flag(False, 'no RADIUS account row exists for this MAC on this router')

        accepted = None
        try:
            with transaction.atomic():
                accepted = authorize_radius_user(router, {'User-Name': mac, 'Service-Type': 'Login-User'})
                raise _Rollback
        except _Rollback:
            pass
        if accepted:
            self.flag(True, f'RADIUS WOULD ACCEPT this device (Session-Timeout {accepted["reply"]["Session-Timeout"]}s, '
                            f'profile "{accepted["reply"].get("Mikrotik-Group", "")}")')
            self.say('  If the router still logs "login failed", the fault is on the router/VPN/FreeRADIUS side:')
            self.say('  check that /ip hotspot profile has use-radius=yes, mac-auth-password matches, and run '
                     '"/system logging add topics=radius,debug" on the router.')
        else:
            self.flag(False, 'RADIUS would REJECT this device')
            for text in problems or ['No cause found in the data; check the router password / FreeRADIUS configuration.']:
                self.say(f'    cause: {text}')
