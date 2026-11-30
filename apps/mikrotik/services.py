"""
MikroTikService: the ONLY place billing/customer code is allowed to touch
MikroTik functionality (Section 13). No view, signal, or model anywhere
else may import librouteros or open a socket directly.

Design:
- `MikroTikBackend` is the interface every real backend implements.
- `RouterOSBackend` queues work for the on-site agent; Django never opens a
  connection to the router itself.
- `NullMikroTikBackend` is used when no active router is configured and
  reports that state explicitly rather than faking live data.
"""
from dataclasses import dataclass
from typing import Optional


class MikroTikConnectionError(Exception):
    """Raised when a router is unreachable, refuses auth, or times out."""


@dataclass
class RouterStatus:
    connected: bool
    detail: str


class MikroTikBackend:
    """Interface implemented by the queued RouterOS and null backends."""

    def __init__(self, router):
        self.router = router  # apps.mikrotik.models.MikroTikRouter

    def connect(self):
        raise NotImplementedError

    def test_connection(self) -> RouterStatus:
        raise NotImplementedError

    def create_user(self, username: str, password: str, profile_name: str, mac_address: str = ''):
        raise NotImplementedError

    def update_user(self, username: str, **fields):
        raise NotImplementedError

    def disable_user(self, username: str):
        raise NotImplementedError

    def delete_user(self, username: str):
        raise NotImplementedError

    def activate_user(self, username: str):
        raise NotImplementedError

    def disconnect_user(self, username: str):
        raise NotImplementedError

    def get_active_users(self):
        raise NotImplementedError

    def get_active_sessions(self):
        raise NotImplementedError

    def get_router_status(self) -> RouterStatus:
        raise NotImplementedError

    def get_user_usage(self, username: str):
        raise NotImplementedError

    def set_bandwidth(self, username: str, rate_limit: str):
        raise NotImplementedError

    def set_session_timeout(self, username: str, timeout: str):
        raise NotImplementedError

    def bypass_mac(self, mac_address: str, comment: str = ''):
        raise NotImplementedError

    def unbypass_mac(self, mac_address: str):
        raise NotImplementedError

    def create_pppoe_secret(self, username: str, password: str, profile_name: str):
        raise NotImplementedError

    def disable_pppoe_user(self, username: str):
        raise NotImplementedError

    def activate_pppoe_user(self, username: str):
        raise NotImplementedError

    def delete_pppoe_user(self, username: str):
        raise NotImplementedError

    def disconnect_pppoe_user(self, username: str):
        raise NotImplementedError


class NullMikroTikBackend(MikroTikBackend):
    """
    Fallback when no active router is configured. Every operation fails
    explicitly rather than pretending to succeed; billing must never
    assume Internet was granted just because a payment succeeded.
    """

    def connect(self):
        raise MikroTikConnectionError('MikroTik not connected.')

    def test_connection(self) -> RouterStatus:
        return RouterStatus(connected=False, detail='MikroTik not connected.')

    def create_user(self, username: str, password: str, profile_name: str, mac_address: str = ''):
        raise MikroTikConnectionError('MikroTik not connected.')

    def update_user(self, username: str, **fields):
        raise MikroTikConnectionError('MikroTik not connected.')

    def disable_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def delete_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def activate_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def disconnect_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def get_active_users(self):
        return []

    def get_active_sessions(self):
        return []

    def get_router_status(self) -> RouterStatus:
        return RouterStatus(connected=False, detail='MikroTik not connected.')

    def get_user_usage(self, username: str):
        return None

    def set_bandwidth(self, username: str, rate_limit: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def set_session_timeout(self, username: str, timeout: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def bypass_mac(self, mac_address: str, comment: str = ''):
        raise MikroTikConnectionError('MikroTik not connected.')

    def unbypass_mac(self, mac_address: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def create_pppoe_secret(self, username: str, password: str, profile_name: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def disable_pppoe_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def activate_pppoe_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def delete_pppoe_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')

    def disconnect_pppoe_user(self, username: str):
        raise MikroTikConnectionError('MikroTik not connected.')


def _pppoe_configuration(subscription):
    from .models import MikroTikSetup

    profile = getattr(subscription.package, 'mikrotik_profile', None)
    if not profile or profile.service_type != profile.ServiceType.PPPOE:
        return None, None, 'This package is not mapped to a PPPoE RouterOS profile.'
    router = profile.router
    if not router.is_active or router.tenant_id != subscription.tenant_id:
        return None, None, 'This package has no active PPPoE router in this business.'
    try:
        setup = router.setup
    except MikroTikSetup.DoesNotExist:
        return None, None, 'Complete the router setup and enable PPPoE before provisioning subscribers.'
    if setup.service_mode not in (setup.ServiceMode.PPPOE, setup.ServiceMode.BOTH):
        return None, None, 'Enable PPPoE in the router setup before provisioning subscribers.'
    return profile, router, None


def connect_pppoe_subscription(subscription, payment=None, voucher=None):
    """Provision a package's PPPoE credential without storing its password."""
    from django.db import transaction
    from django.utils import timezone
    from apps.mikrotik.credentials import pppoe_credentials
    from .models import InternetSession, MikroTikJob, MikroTikSetup

    if not subscription.is_currently_entitled():
        return 'This subscription is not currently entitled.'
    profile, router, warning = _pppoe_configuration(subscription)
    if warning:
        return warning
    setup = router.setup

    username, password = pppoe_credentials(subscription)
    with transaction.atomic():
        subscription.mikrotik_username = username
        subscription.save(update_fields=['mikrotik_username', 'updated_at'])
        if setup.access_backend == MikroTikSetup.AccessBackend.RADIUS:
            from .radius import sync_pppoe_account
            sync_pppoe_account(subscription, router, profile)
            return None
        if not InternetSession.objects.filter(
            subscription=subscription, router=router,
            mikrotik_username=username, status=InternetSession.Status.ACTIVE,
        ).exists():
            InternetSession.objects.create(
                customer=subscription.customer,
                subscription=subscription,
                payment=payment,
                voucher=voucher,
                router=router,
                mikrotik_username=username,
                login_time=timezone.now(),
                status=InternetSession.Status.ACTIVE,
            )

        latest_job = MikroTikJob.objects.filter(
            router=router,
            job_type=MikroTikJob.JobType.CREATE_PPPOE_SECRET,
            payload__username=username,
        ).order_by('-created_at').first()
        if latest_job and latest_job.status in (
            MikroTikJob.Status.PENDING, MikroTikJob.Status.DONE,
        ):
            return None
        get_mikrotik_service(router).create_pppoe_secret(
            username=username, password=password, profile_name=profile.profile_name,
        )
    return None

def package_delivery_problem(package, mac_address=''):
    """
    Why a customer who pays for this package right now could NOT be connected, or ''.
    Checked BEFORE any M-Pesa prompt so nobody is charged for access we cannot deliver.
    """
    from .models import MikroTikProfile

    profile = getattr(package, 'mikrotik_profile', None)
    if profile is None:
        return 'not_mapped'
    router = profile.router
    if not router.is_active or router.tenant_id != package.tenant_id:
        return 'not_mapped'
    if profile.service_type == MikroTikProfile.ServiceType.HOTSPOT and not mac_address:
        return 'no_device'
    return ''


def connect_payment_device(request, payment):
    """
    THE ownership boundary is the Payment, not the Subscription or the
    Customer (Section 9 of the connection-architecture spec). A
    Subscription can be shared by several renewal payments under the
    default EXTEND behavior, so using it for device identity let one
    payment's reconnect silently kick off a DIFFERENT payment's device.
    payment.mac_address is the single source of truth for "which device
    currently owns this specific M-Pesa code" - read before this call to
    get the OLD device, written at the end to record the NEW one.

    Three cases, matched exactly to the spec:
      A) old_mac blank            -> just bypass new_mac
      B) old_mac == new_mac       -> re-assert bypass (idempotent, no unbypass)
      C) old_mac != new_mac       -> bypass new_mac FIRST (priority), then
                                      unbypass old_mac (secondary cleanup)

    Never touches another payment's mac_address or session - the old_mac
    compared here came from THIS payment's own row, so it cannot belong
    to anyone else's payment by construction.

    Returns a warning string if the router couldn't be reached (never
    pretends success it can't back up - Section 5), or None if clean.
    """
    from django.db import transaction
    from django.utils import timezone
    from apps.billing.models import Subscription
    from .models import InternetSession, MikroTikJob
    import re

    subscription = getattr(payment, 'subscription', None) or Subscription.objects.filter(
        customer=payment.customer, package=payment.package, status=Subscription.Status.ACTIVE,
        expiry_time__gt=timezone.now(),
    ).order_by('-expiry_time').first()
    if subscription:
        profile = getattr(subscription.package, 'mikrotik_profile', None)
        if profile and profile.service_type == profile.ServiceType.PPPOE:
            return connect_pppoe_subscription(subscription, payment=payment)

    raw_mac = (
        request.GET.get('mac') or request.POST.get('mac') or payment.mac_address
    ).upper().replace('-', ':')
    new_mac = raw_mac if re.fullmatch(r'([0-9A-F]{2}:){5}[0-9A-F]{2}', raw_mac) else ''

    if not new_mac:
        return ("Your account is valid and your time is reserved, but we "
                "couldn't detect your device's MAC address. Please reconnect "
                "to the Wi-Fi hotspot and open the payment page again from there.")

    with transaction.atomic():
        payment = type(payment).objects.select_for_update().get(pk=payment.pk)
        old_mac = payment.mac_address

        subscription = getattr(payment, 'subscription', None) or Subscription.objects.filter(
            customer=payment.customer, status=Subscription.Status.ACTIVE, expiry_time__gt=timezone.now(),
        ).order_by('-expiry_time').first()
        if not subscription:
            return "Your account is valid, but no active package was found to attach this device to."

        if subscription.mikrotik_username != new_mac:
            subscription.mikrotik_username = new_mac
            subscription.save(update_fields=['mikrotik_username', 'updated_at'])

        ip_address = (
            request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
            or request.META.get('REMOTE_ADDR')
        )
        mikrotik_profile = getattr(subscription.package, 'mikrotik_profile', None)
        router = None
        if (
            mikrotik_profile
            and mikrotik_profile.router.is_active
            and mikrotik_profile.router.tenant_id == subscription.tenant_id
        ):
            router = mikrotik_profile.router
        warning = None

        service = get_mikrotik_service(router) if router else None
        if not isinstance(service, RadiusBackend):
            InternetSession.objects.update_or_create(
                payment=payment, mac_address=new_mac,
                defaults={
                    'customer': payment.customer, 'subscription': subscription, 'router': router,
                    'ip_address': ip_address, 'status': InternetSession.Status.ACTIVE,
                    'login_time': timezone.now(), 'mikrotik_username': new_mac,
                },
            )

        if payment.mac_address != new_mac:
            payment.mac_address = new_mac
            payment.save(update_fields=['mac_address', 'updated_at'])

        # PRIORITY: get the NEW device online first. bypass_mac is what
        # actually grants internet - queued and run by the agent before
        # anything about the old device, so the waiting customer is never
        # delayed by cleanup work for a different device.
        if router:
            try:
                service.bypass_mac(
                    new_mac, comment=f'payment{payment.id} until {subscription.expiry_time}',
                )
            except MikroTikConnectionError:
                warning = ("Your account is valid and your time is reserved, but we "
                           "couldn't reach the router to get you online just now. "
                           "Try again in a minute, or contact support.")
            try:
                job = service.create_user(
                    username=new_mac, password=new_mac,
                    profile_name=mikrotik_profile.profile_name, mac_address=new_mac,
                )
                if job and job.status == MikroTikJob.Status.FAILED and not warning:
                    warning = (f"We couldn't get you online automatically "
                               f"({job.result_detail or 'router error'}). "
                               f"Try reconnecting to the WiFi in a minute, or contact support.")
            except MikroTikConnectionError:
                if not warning:
                    warning = ("Your account is valid and your time is reserved, but we "
                               "couldn't reach the router to get you online just now. "
                               "Try again in a minute, or contact support.")
        else:
            warning = (
                f"Your account is valid and your time is reserved, but the "
                f"\u201c{subscription.package.name}\u201d package is not mapped to an active "
                f"MikroTik router in this business."
            )

        # SECONDARY: release the old device, strictly after the new
        # device's bypass job is already ahead of it in the queue. Case A
        # (no old_mac) and Case B (old_mac == new_mac) skip this entirely.
        if old_mac and old_mac != new_mac:
            old_session = InternetSession.objects.filter(
                payment=payment, mac_address=old_mac, status=InternetSession.Status.ACTIVE,
            ).first()
            old_router = old_session.router if old_session and old_session.router_id else router
            if old_router:
                service = get_mikrotik_service(old_router)
                try:
                    service.unbypass_mac(old_mac)
                    service.disconnect_user(old_mac)
                except MikroTikConnectionError:
                    if not warning:
                        warning = ("Your old device couldn't be reached to disconnect it "
                                   "automatically - it may still show as online until it "
                                   "times out on its own.")
            if old_session:
                old_session.status = InternetSession.Status.CLOSED
                old_session.logout_time = timezone.now()
                old_session.save(update_fields=['status', 'logout_time'])

        return warning
def connect_voucher_device(request, voucher):
    """
    Voucher-equivalent of connect_payment_device   identical three-case
    ownership logic, but scoped to a Voucher instead of a Payment, since
    vouchers bypass M-Pesa entirely and have no Payment row at all. Kept
    as a fully separate function (not a generalization of
    connect_payment_device) so the M-Pesa path can never be affected by
    anything here.
    """
    from django.db import transaction
    from django.utils import timezone
    from apps.billing.models import Subscription
    from .models import InternetSession
    import re

    subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
    if subscription:
        profile = getattr(subscription.package, 'mikrotik_profile', None)
        if profile and profile.service_type == profile.ServiceType.PPPOE:
            return connect_pppoe_subscription(subscription, voucher=voucher)

    raw_mac = (
        request.GET.get('mac') or request.POST.get('mac') or voucher.mac_address
    ).upper().replace('-', ':')
    new_mac = raw_mac if re.fullmatch(r'([0-9A-F]{2}:){5}[0-9A-F]{2}', raw_mac) else ''

    if not new_mac:
        return ("Your voucher is valid and your time is reserved, but we "
                "couldn't detect your device's MAC address. Please reconnect "
                "to the Wi-Fi hotspot and open the voucher page again from there.")

    with transaction.atomic():
        voucher = type(voucher).objects.select_for_update().get(pk=voucher.pk)
        old_mac = voucher.mac_address

        subscription = Subscription.objects.filter(voucher=voucher).order_by('-created_at').first()
        if not subscription:
            return "Your voucher is valid, but no active package was found to attach this device to."

        if subscription.mikrotik_username != new_mac:
            subscription.mikrotik_username = new_mac
            subscription.save(update_fields=['mikrotik_username', 'updated_at'])

        ip_address = (
            request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
            or request.META.get('REMOTE_ADDR')
        )
        mikrotik_profile = getattr(subscription.package, 'mikrotik_profile', None)
        router = None
        if (
            mikrotik_profile
            and mikrotik_profile.router.is_active
            and mikrotik_profile.router.tenant_id == subscription.tenant_id
        ):
            router = mikrotik_profile.router
        warning = None

        # The session (and its login_time) MUST be written BEFORE the
        # bypass job is queued. voucher_status only trusts a DONE
        # BYPASS_MAC job created at/after session.login_time - when this
        # ran after the bypass, the job always predated login_time, so
        # the router granted internet but the page sat on "Connecting"
        # until it timed out. connect_payment_device already does it in
        # this order, which is why M-Pesa reconnect never had the delay.
        service = get_mikrotik_service(router) if router else None
        if not isinstance(service, RadiusBackend):
            InternetSession.objects.update_or_create(
                voucher=voucher, mac_address=new_mac,
                defaults={
                    'customer': voucher.customer, 'subscription': subscription, 'router': router,
                    'ip_address': ip_address, 'status': InternetSession.Status.ACTIVE,
                    'login_time': timezone.now(), 'mikrotik_username': new_mac,
                },
            )

        # PRIORITY: get the NEW device online first. Releasing the old
        # device is real but genuinely secondary   it must never delay
        # granting access to the device that's actually waiting right now.
        if router:
            try:
                service.bypass_mac(
                    new_mac, comment=f'voucher{voucher.id} until {subscription.expiry_time}',
                )
                service.create_user(
                    username=new_mac, password=new_mac,
                    profile_name=mikrotik_profile.profile_name, mac_address=new_mac,
                )
            except MikroTikConnectionError:
                warning = ("Your voucher is valid and your time is reserved, but we "
                           "couldn't reach the router to get you online just now. "
                           "Try again in a minute, or contact support.")
        else:
            warning = (
                f"Your voucher is valid and your time is reserved, but the "
                f"\u201c{subscription.package.name}\u201d package is not mapped to an active "
                f"MikroTik router in this business."
            )

        if voucher.mac_address != new_mac:
            voucher.mac_address = new_mac
            voucher.save(update_fields=['mac_address'])

        # SECONDARY: release the old device now, strictly after the new
        # one's bypass job is already ahead in the queue.
        if old_mac and old_mac != new_mac:
            old_session = InternetSession.objects.filter(
                voucher=voucher, mac_address=old_mac, status=InternetSession.Status.ACTIVE,
            ).first()
            old_router = old_session.router if old_session and old_session.router_id else router
            if old_router:
                service = get_mikrotik_service(old_router)
                try:
                    service.unbypass_mac(old_mac)
                    service.disconnect_user(old_mac)
                except MikroTikConnectionError:
                    if not warning:
                        warning = ("Your old device couldn't be reached to disconnect it "
                                   "automatically   it may still show as online until it "
                                   "times out on its own.")
            if old_session:
                old_session.status = InternetSession.Status.CLOSED
                old_session.logout_time = timezone.now()
                old_session.save(update_fields=['status', 'logout_time'])

        return warning


class RouterOSBackend(MikroTikBackend):
    """
    The real backend. Since Django and the router (on-site LAN)
    can't talk directly, this never opens a socket to RouterOS itself  
    it writes a MikroTikJob row, which the on-site agent (agent/agent.py)
    picks up over HTTPS polling and executes on the LAN.

    Important honesty note (Section 36): a queued job is NOT a confirmed
    result. create_user()/disconnect_user() returning here only means
    "Django has asked for this"   not "the router has done it yet". The
    agent reports back via the /api/mikrotik/jobs/<id>/complete/ endpoint,
    and test_connection() below only trusts a recent agent heartbeat, not
    the existence of a queued job.
    """

    def _enqueue(self, job_type, payload):
        from .models import MikroTikJob
        return MikroTikJob.objects.create(router=self.router, job_type=job_type, payload=payload)

    def connect(self):
        return True  # no live socket to open from here; see class docstring

    def test_connection(self) -> RouterStatus:
        from django.utils import timezone
        if not self.router.last_checked_at:
            return RouterStatus(connected=False, detail='No heartbeat received from the on-site agent yet.')
        age = (timezone.now() - self.router.last_checked_at).total_seconds()
        if age > 60:
            return RouterStatus(connected=False, detail=f'Agent heartbeat is {int(age)}s old   agent may be offline.')
        return RouterStatus(connected=True, detail='Agent checked in recently.')

    def create_user(self, username: str, password: str, profile_name: str, mac_address: str = ''):
        return self._enqueue(
            'CREATE_USER',
            {'username': username, 'password': password, 'profile_name': profile_name, 'mac_address': mac_address},
        )

    def disconnect_user(self, username: str):
        self._enqueue('DISCONNECT_USER', {'username': username})

    def get_router_status(self) -> RouterStatus:
        return self.test_connection()

    def update_user(self, username: str, **fields):
        self._enqueue('UPDATE_USER', {'username': username, 'fields': fields})

    def disable_user(self, username: str):
        self._enqueue('DISABLE_USER', {'username': username})

    def delete_user(self, username: str):
        self._enqueue('DELETE_USER', {'username': username})

    def activate_user(self, username: str):
        self._enqueue('ACTIVATE_USER', {'username': username})

    def set_bandwidth(self, username: str, rate_limit: str):
        self._enqueue('SET_BANDWIDTH', {'username': username, 'rate_limit': rate_limit})

    def set_session_timeout(self, username: str, timeout: str):
        self._enqueue('SET_SESSION_TIMEOUT', {'username': username, 'timeout': timeout})

    def bypass_mac(self, mac_address: str, comment: str = ''):
        """
        Grants a device internet immediately, with no hotspot login form
        involved  the agent adds it to /ip/hotspot/ip-binding as
        'bypassed', so its traffic simply stops being intercepted. This
        is what makes 'pay -> instantly online' possible: no credentials
        to type, no second page, no cross-origin form post to the
        router's (http, not https) login URL from our https site.
        """
        self._enqueue('BYPASS_MAC', {'mac_address': mac_address, 'comment': comment})

    def unbypass_mac(self, mac_address: str):
        self._enqueue('UNBYPASS_MAC', {'mac_address': mac_address})

    def create_pppoe_secret(self, username: str, password: str, profile_name: str):
        return self._enqueue(
            'CREATE_PPPOE_SECRET',
            {'username': username, 'password': password, 'profile_name': profile_name},
        )

    def disable_pppoe_user(self, username: str):
        return self._enqueue('DISABLE_PPPOE_SECRET', {'username': username})

    def activate_pppoe_user(self, username: str):
        return self._enqueue('ACTIVATE_PPPOE_SECRET', {'username': username})

    def delete_pppoe_user(self, username: str):
        return self._enqueue('DELETE_PPPOE_SECRET', {'username': username})

    def disconnect_pppoe_user(self, username: str):
        return self._enqueue('DISCONNECT_PPPOE_USER', {'username': username})

    # These three are read-only "what does the router say right now"
    # queries. Since Django can't open a live socket to the router (see
    # class docstring), they read the last snapshot the agent pushed on
    # its most recent heartbeat rather than blocking on a queued job.
    # If that snapshot is stale (agent offline), that's visible via
    # test_connection()/get_router_status()   callers should check that
    # too rather than trusting this data blindly (Section 36).
    def get_active_users(self):
        return self.router.cached_active_users or []

    def get_active_sessions(self):
        return self.router.cached_active_sessions or []

    def get_user_usage(self, username: str):
        for session in self.router.cached_active_sessions or []:
            if session.get('username') == username:
                return session
        return None


class RadiusBackend(MikroTikBackend):
    """Provision customer access in the central RADIUS account store."""

    STALE_ACTIVITY_SECONDS = 420

    def _account(self, service_type, username):
        from .models import MikroTikRadiusAccount
        return MikroTikRadiusAccount.objects.filter(
            router=self.router,
            service_type=service_type,
            username=username,
        )

    def connect(self):
        return self.test_connection().connected

    def test_connection(self) -> RouterStatus:
        from django.utils import timezone
        if not self.router.last_radius_activity_at:
            return RouterStatus(connected=False, detail='No RADIUS requests received from this router yet.')
        age = (timezone.now() - self.router.last_radius_activity_at).total_seconds()
        if age > self.STALE_ACTIVITY_SECONDS:
            return RouterStatus(
                connected=False,
                detail=f'Last RADIUS activity was {int(age)}s ago; verify the router VPN and RADIUS link.',
            )
        return RouterStatus(connected=True, detail='RADIUS requests are arriving from this router.')

    def get_router_status(self) -> RouterStatus:
        return self.test_connection()

    def _sync_hotspot(self, mac_address):
        from .radius import sync_hotspot_account
        return sync_hotspot_account(self.router, mac_address.upper().replace('-', ':'))

    def create_user(self, username: str, password: str, profile_name: str, mac_address: str = ''):
        self._sync_hotspot(mac_address or username)
        return None

    def update_user(self, username: str, **fields):
        account = self._account('HOTSPOT', username).first()
        if account and 'rate_limit' in fields:
            account.rate_limit = fields['rate_limit']
            account.save(update_fields=['rate_limit', 'updated_at'])
        return account

    def disable_user(self, username: str):
        return self._sync_hotspot(username)

    def delete_user(self, username: str):
        return self._sync_hotspot(username)

    def activate_user(self, username: str):
        return self._sync_hotspot(username)

    def disconnect_user(self, username: str):
        from django.db.models import Q
        from .models import InternetSession
        from .coa import RadiusCoAError, disconnect_session

        active_sessions = InternetSession.objects.filter(
            router=self.router,
        ).filter(
            Q(mikrotik_username=username) | Q(mac_address=username),
        ).filter(
            radius_session_id__gt='',
            status=InternetSession.Status.ACTIVE,
        )
        for session in active_sessions.iterator():
            try:
                disconnect_session(self.router, session)
            except RadiusCoAError as exc:
                raise MikroTikConnectionError(str(exc)) from exc

    def get_active_users(self):
        return self.get_active_sessions()

    def get_active_sessions(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import InternetSession
        return list(
            InternetSession.objects.filter(
                router=self.router,
                status=InternetSession.Status.ACTIVE,
                radius_session_id__gt='',
                last_usage_at__gte=timezone.now() - timedelta(minutes=7),
            ).values(
                'radius_session_id', 'mikrotik_username', 'mac_address',
                'ip_address', 'last_usage_at', 'bytes_uploaded', 'bytes_downloaded',
            )
        )

    def get_user_usage(self, username: str):
        return next(
            (session for session in self.get_active_sessions() if session['mikrotik_username'] == username),
            None,
        )

    def set_bandwidth(self, username: str, rate_limit: str):
        account = self._account('HOTSPOT', username).first()
        if account:
            account.rate_limit = rate_limit
            account.save(update_fields=['rate_limit', 'updated_at'])
        return account

    def set_session_timeout(self, username: str, timeout: str):
        return None

    def bypass_mac(self, mac_address: str, comment: str = ''):
        return self._sync_hotspot(mac_address)

    def unbypass_mac(self, mac_address: str):
        return self._sync_hotspot(mac_address)

    def create_pppoe_secret(self, username: str, password: str, profile_name: str):
        from apps.billing.models import Subscription
        from .radius import sync_pppoe_account
        subscription = Subscription.objects.filter(
            mikrotik_username=username,
            package__mikrotik_profile__router=self.router,
        ).order_by('-created_at').first()
        if not subscription:
            return None
        return sync_pppoe_account(subscription, self.router)

    def disable_pppoe_user(self, username: str):
        return self._account('PPPOE', username).update(is_enabled=False)

    def activate_pppoe_user(self, username: str):
        return self.create_pppoe_secret(username, '', '')

    def delete_pppoe_user(self, username: str):
        return self.disable_pppoe_user(username)

    def disconnect_pppoe_user(self, username: str):
        return self.disconnect_user(username)


def get_mikrotik_service(router) -> MikroTikBackend:
    """
    Factory the rest of the app calls. RouterOSBackend enqueues jobs for
    the on-site agent; NullMikroTikBackend is the honest fallback when
    there's no active router configured at all.
    """
    if router and router.is_active:
        from .models import MikroTikSetup
        try:
            setup = router.setup
        except MikroTikSetup.DoesNotExist:
            setup = None
        if setup and setup.access_backend == MikroTikSetup.AccessBackend.RADIUS:
            return RadiusBackend(router)
        return RouterOSBackend(router)
    return NullMikroTikBackend(router)


def latest_bypass_job(router, mac_address, since):
    from .models import MikroTikJob

    return MikroTikJob.objects.filter(
        router=router,
        job_type=MikroTikJob.JobType.BYPASS_MAC,
        payload__mac_address=mac_address,
        created_at__gte=since,
    ).order_by('-created_at').first()