import uuid
import ipaddress
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.billing.models import Subscription

from .credentials import pppoe_credentials
from .models import InternetSession, MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter


def _hotspot_subscriptions(router, mac_address):
    return Subscription._base_manager.filter(
        tenant_id=router.tenant_id,
        status=Subscription.Status.ACTIVE,
        expiry_time__gt=timezone.now(),
        mikrotik_username=mac_address,
        package__mikrotik_profile__router=router,
        package__mikrotik_profile__service_type=MikroTikProfile.ServiceType.HOTSPOT,
    ).select_related('package__mikrotik_profile', 'customer').order_by('-expiry_time')


def sync_hotspot_account(router, mac_address):
    from django.db.models import Max

    subscriptions = _hotspot_subscriptions(router, mac_address)
    latest = subscriptions.first()
    account = MikroTikRadiusAccount._base_manager.filter(
        router=router,
        service_type=MikroTikRadiusAccount.ServiceType.HOTSPOT,
        username=mac_address,
    ).first()
    if not latest or not router.radius_hotspot_password:
        if account and account.is_enabled:
            account.is_enabled = False
            account.save(update_fields=['is_enabled', 'updated_at'])
        return None

    expiry = subscriptions.aggregate(expiry=Max('expiry_time'))['expiry']
    profile = latest.package.mikrotik_profile
    with transaction.atomic():
        account, _ = MikroTikRadiusAccount._base_manager.update_or_create(
            router=router,
            service_type=MikroTikRadiusAccount.ServiceType.HOTSPOT,
            username=mac_address,
            defaults={
                'tenant_id': router.tenant_id,
                'password': router.radius_hotspot_password,
                'subscription': latest,
                'profile_name': profile.profile_name,
                'rate_limit': profile.rate_limit,
                'expires_at': expiry,
                'is_enabled': True,
            },
        )
    return account


def sync_pppoe_account(subscription, router, profile=None):
    if not subscription.is_currently_entitled():
        return None
    profile = profile or getattr(subscription.package, 'mikrotik_profile', None)
    if not profile or profile.service_type != MikroTikProfile.ServiceType.PPPOE:
        return None
    username, password = pppoe_credentials(subscription)
    account, _ = MikroTikRadiusAccount._base_manager.update_or_create(
        router=router,
        service_type=MikroTikRadiusAccount.ServiceType.PPPOE,
        username=username,
        defaults={
            'tenant_id': router.tenant_id,
            'password': password,
            'subscription': subscription,
            'profile_name': profile.profile_name,
            'rate_limit': profile.rate_limit,
            'expires_at': subscription.expiry_time,
            'is_enabled': True,
        },
    )
    subscription.mikrotik_username = username
    subscription.save(update_fields=['mikrotik_username', 'updated_at'])
    return account


def pppoe_radius_account_ready(subscription, router, username):
    return MikroTikRadiusAccount.objects.filter(
        router=router,
        subscription=subscription,
        service_type=MikroTikRadiusAccount.ServiceType.PPPOE,
        username=username,
        is_enabled=True,
        expires_at__gt=timezone.now(),
    ).exists()


def has_recent_radius_session(subscription, router, username):
    return InternetSession.objects.filter(
        router=router,
        subscription=subscription,
        mikrotik_username=username,
        radius_session_id__gt='',
        status=InternetSession.Status.ACTIVE,
        last_usage_at__gte=timezone.now() - timedelta(minutes=7),
    ).exists()


def service_type_from_radius_attributes(attributes):
    framed_protocol = radius_attribute(attributes, 'Framed-Protocol', '').upper()
    service_type = radius_attribute(attributes, 'Service-Type', '').upper()
    if framed_protocol == 'PPP' or service_type.startswith('FRAMED'):
        return MikroTikRadiusAccount.ServiceType.PPPOE
    return MikroTikRadiusAccount.ServiceType.HOTSPOT


def _canonical_username(username, service_type):
    if service_type != MikroTikRadiusAccount.ServiceType.HOTSPOT:
        return username
    compact = username.replace(':', '').replace('-', '')
    if re.fullmatch(r'[0-9A-Fa-f]{12}', compact):
        return ':'.join(compact[index:index + 2] for index in range(0, 12, 2)).upper()
    return username


def radius_attribute(attributes, name, default=''):
    value = attributes.get(name, default)
    if isinstance(value, dict):
        value = value.get('value', default)
    if isinstance(value, list):
        return str(value[0]) if value else default
    return str(value) if value is not None else default


def radius_client_router(client_identifier):
    try:
        identifier = uuid.UUID(str(client_identifier))
        return MikroTikRouter._base_manager.get(
            radius_nas_identifier=identifier,
            is_active=True,
        )
    except (MikroTikRouter.DoesNotExist, ValueError, AttributeError):
        return None


def authorize_radius_user(router, attributes):
    username = radius_attribute(attributes, 'User-Name').strip()
    if not username:
        return None
    service_type = service_type_from_radius_attributes(attributes)
    username = _canonical_username(username, service_type)
    account = MikroTikRadiusAccount._base_manager.filter(
        router=router,
        service_type=service_type,
        username=username,
        is_enabled=True,
        expires_at__gt=timezone.now(),
        subscription__status=Subscription.Status.ACTIVE,
        subscription__expiry_time__gt=timezone.now(),
    ).select_related('subscription').first()
    if not account:
        return None

    remaining = min(
        2_147_483_647,
        max(1, int((account.expires_at - timezone.now()).total_seconds())),
    )
    reply = {
        'Session-Timeout': remaining,
        'Acct-Interim-Interval': 300,
    }
    if account.rate_limit:
        reply['Mikrotik-Rate-Limit'] = account.rate_limit
    if account.profile_name:
        reply['Mikrotik-Group'] = account.profile_name
    return {
        'control': {'Cleartext-Password': account.password},
        'reply': reply,
    }


def _octets(attributes, name, gigawords_name):
    try:
        octets = int(radius_attribute(attributes, name, '0'))
        gigawords = int(radius_attribute(attributes, gigawords_name, '0'))
    except (TypeError, ValueError):
        return 0
    return min(2_147_483_647, max(0, octets) + max(0, gigawords) * (2 ** 32))


def record_radius_accounting(router, attributes):
    username = radius_attribute(attributes, 'User-Name').strip()
    session_id = radius_attribute(attributes, 'Acct-Session-Id').strip()
    status = radius_attribute(attributes, 'Acct-Status-Type').strip().lower()
    if (
        not username or len(username) > 100 or not session_id or len(session_id) > 128
        or status not in ('start', 'interim-update', 'stop')
    ):
        return False

    service_type = service_type_from_radius_attributes(attributes)
    username = _canonical_username(username, service_type)
    account = MikroTikRadiusAccount._base_manager.filter(
        router=router,
        service_type=service_type,
        username=username,
    ).select_related('subscription', 'subscription__customer').first()
    if not account:
        return False

    subscription = account.subscription
    calling_station_id = radius_attribute(attributes, 'Calling-Station-Id')
    mac_address = calling_station_id.upper().replace('-', ':')
    if not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', mac_address):
        mac_address = ''
    ip_address = radius_attribute(attributes, 'Framed-IP-Address')
    try:
        ip_address = str(ipaddress.ip_address(ip_address)) if ip_address else None
    except ValueError:
        ip_address = None
    now = timezone.now()
    starts = status == 'start'
    stopped = status == 'stop'
    defaults = {
        'tenant_id': router.tenant_id,
        'customer': subscription.customer,
        'subscription': subscription,
        'payment': subscription.payment,
        'voucher': subscription.voucher,
        'router': router,
        'mikrotik_username': username,
        'mac_address': mac_address,
        'ip_address': ip_address,
        'login_time': now if starts else None,
        'logout_time': now if stopped else None,
        'bytes_uploaded': _octets(attributes, 'Acct-Input-Octets', 'Acct-Input-Gigawords'),
        'bytes_downloaded': _octets(attributes, 'Acct-Output-Octets', 'Acct-Output-Gigawords'),
        'last_usage_at': now,
        'status': InternetSession.Status.CLOSED if stopped else InternetSession.Status.ACTIVE,
    }
    if not starts:
        defaults.pop('login_time')
    if not stopped:
        defaults.pop('logout_time')
    session, created = InternetSession._base_manager.get_or_create(
        router=router,
        radius_session_id=session_id,
        defaults=defaults,
    )
    if not created:
        if starts and session.status == InternetSession.Status.CLOSED:
            defaults['login_time'] = now
        else:
            defaults.pop('tenant_id')
            defaults.pop('customer')
            defaults.pop('subscription')
            defaults.pop('payment')
            defaults.pop('voucher')
            if session.status == InternetSession.Status.CLOSED:
                defaults['status'] = InternetSession.Status.CLOSED
            if starts:
                defaults.pop('login_time', None)
        for field, value in defaults.items():
            setattr(session, field, value)
        session.save(update_fields=list(defaults.keys()))
    router.last_radius_activity_at = now
    router.save(update_fields=['last_radius_activity_at', 'updated_at'])
    return True
