import uuid
import ipaddress
import re
from datetime import timedelta

from django.db import transaction
from django.conf import settings
from django.utils import timezone

from apps.billing.models import Subscription, TenantSubscription
from apps.tenants.models import Tenant

from .credentials import pppoe_credentials
from .models import InternetSession, MikroTikProfile, MikroTikRadiusAccount, MikroTikRouter

MAX_RADIUS_COUNTER = (2 ** 63) - 1
MAX_RADIUS_OCTETS = (2 ** 32) - 1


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
    tenant = Tenant.objects.get(pk=router.tenant_id)
    if tenant.status == Tenant.Status.CLOSED:
        return None
    # While a tenant is suspended (or its platform subscription has lapsed) the
    # customer portal is switched off, so nobody can buy or renew. Customers who
    # already paid keep service until their own package expires, because the
    # account lookup below requires an unexpired paid subscription and the reply
    # carries a Session-Timeout equal to the time left. Set
    # SUSPENDED_TENANTS_HONOUR_PAID_ACCESS=False to cut everyone off instead.
    if not getattr(settings, 'SUSPENDED_TENANTS_HONOUR_PAID_ACCESS', True):
        if tenant.status == Tenant.Status.SUSPENDED:
            return None
        if TenantSubscription.objects.filter(
            tenant_id=router.tenant_id,
            status__in=[
                TenantSubscription.Status.TRIAL,
                TenantSubscription.Status.ACTIVE,
                TenantSubscription.Status.PAST_DUE,
            ],
            current_period_end__lte=timezone.now(),
        ).exists():
            return None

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
    if not account and service_type == MikroTikRadiusAccount.ServiceType.HOTSPOT:
        # A customer can be entitled (paid, unexpired, device MAC recorded) without a RADIUS
        # account row yet: the account is normally written at payment time, and that step can
        # be missed (router password set later, a transient error, a router re-registered).
        # Build it now from the paid subscription rather than rejecting a paying customer.
        # sync_hotspot_account only creates an account when a paid subscription for exactly
        # this MAC on this router exists, so this cannot admit anyone who has not paid.
        if sync_hotspot_account(router, username) is not None:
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
    return min(MAX_RADIUS_COUNTER, max(0, octets) + max(0, gigawords) * (2 ** 32))


def _counter_delta(current, previous):
    if previous is None:
        return current
    if current >= previous:
        return current - previous
    if current <= MAX_RADIUS_OCTETS and previous <= MAX_RADIUS_OCTETS:
        return MAX_RADIUS_OCTETS + 1 - previous + current
    return current


def _publish_usage_update(session):
    import logging

    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    try:
        async_to_sync(channel_layer.group_send)(
            f'tenant_usage_{session.tenant_id}',
            {
                'type': 'usage.session',
                'data': {
                    'id': session.pk,
                    'router': session.router.name if session.router else '',
                    'username': session.mikrotik_username,
                    'status': session.status,
                    'upload_rate_bps': session.upload_rate_bps,
                    'download_rate_bps': session.download_rate_bps,
                    'bytes_uploaded': session.bytes_uploaded,
                    'bytes_downloaded': session.bytes_downloaded,
                    'last_usage_at': session.last_usage_at.isoformat() if session.last_usage_at else '',
                },
            },
        )
    except Exception:
        logging.getLogger(__name__).exception(
            'Realtime usage broadcast failed for router=%s session=%s',
            session.router_id,
            session.pk,
        )


def record_radius_accounting(router, attributes):
    username = radius_attribute(attributes, 'User-Name').strip()
    session_id = radius_attribute(attributes, 'Acct-Session-Id').strip()
    unique_session_id = radius_attribute(attributes, 'Acct-Unique-Session-Id').strip()
    status = radius_attribute(attributes, 'Acct-Status-Type').strip().lower()
    if (
        not username or len(username) > 100
        or (not session_id and not unique_session_id)
        or len(session_id) > 128 or len(unique_session_id) > 128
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
    input_octets = _octets(attributes, 'Acct-Input-Octets', 'Acct-Input-Gigawords')
    output_octets = _octets(attributes, 'Acct-Output-Octets', 'Acct-Output-Gigawords')
    defaults = {
        'tenant_id': router.tenant_id,
        'customer': subscription.customer,
        'subscription': subscription,
        'payment': subscription.payment,
        'voucher': subscription.voucher,
        'router': router,
        'radius_session_id': session_id,
        'radius_unique_session_id': unique_session_id,
        'mikrotik_username': username,
        'mac_address': mac_address,
        'ip_address': ip_address,
        'login_time': now if starts else None,
        'logout_time': now if stopped else None,
        'last_accounting_input_octets': input_octets,
        'last_accounting_output_octets': output_octets,
        'last_accounting_at': now,
        'bytes_uploaded': input_octets,
        'bytes_downloaded': output_octets,
        'upload_rate_bps': 0,
        'download_rate_bps': 0,
        'last_usage_at': now,
        'status': InternetSession.Status.CLOSED if stopped else InternetSession.Status.ACTIVE,
    }
    if not starts:
        defaults.pop('login_time')
    if not stopped:
        defaults.pop('logout_time')
    session_lookup = (
        {'router': router, 'radius_unique_session_id': unique_session_id}
        if unique_session_id else {
            'router': router,
            'radius_session_id': session_id,
            'radius_unique_session_id': '',
        }
    )
    with transaction.atomic():
        session = None
        if unique_session_id:
            session = InternetSession._base_manager.filter(
                router=router,
                radius_unique_session_id=unique_session_id,
            ).first()
        if session is None and session_id:
            session = InternetSession._base_manager.filter(
                router=router,
                radius_session_id=session_id,
            ).order_by('-last_accounting_at').first()
            if (
                session
                and unique_session_id
                and session.radius_unique_session_id
                and session.radius_unique_session_id != unique_session_id
            ):
                session = None
        if session is None:
            session, created = InternetSession._base_manager.get_or_create(
                **session_lookup,
                defaults=defaults,
            )
        else:
            session = InternetSession._base_manager.select_for_update().get(pk=session.pk)
            created = False
        if not created:
            if not session_id:
                defaults.pop('radius_session_id')
            if not unique_session_id:
                defaults.pop('radius_unique_session_id')
            if starts and session.status == InternetSession.Status.CLOSED:
                defaults['login_time'] = now
                defaults['bytes_uploaded'] = input_octets
                defaults['bytes_downloaded'] = output_octets
                defaults['upload_rate_bps'] = 0
                defaults['download_rate_bps'] = 0
            else:
                for field in ('tenant_id', 'customer', 'subscription', 'payment', 'voucher'):
                    defaults.pop(field)
                defaults.pop('login_time', None)
                elapsed = (
                    (now - session.last_accounting_at).total_seconds()
                    if session.last_accounting_at else 0
                )
                upload_delta = _counter_delta(
                    input_octets, session.last_accounting_input_octets,
                )
                download_delta = _counter_delta(
                    output_octets, session.last_accounting_output_octets,
                )
                defaults['bytes_uploaded'] = min(
                    MAX_RADIUS_COUNTER, session.bytes_uploaded + upload_delta,
                )
                defaults['bytes_downloaded'] = min(
                    MAX_RADIUS_COUNTER, session.bytes_downloaded + download_delta,
                )
                if elapsed > 0 and not stopped:
                    defaults['upload_rate_bps'] = int(upload_delta * 8 / elapsed)
                    defaults['download_rate_bps'] = int(download_delta * 8 / elapsed)
                else:
                    defaults['upload_rate_bps'] = 0
                    defaults['download_rate_bps'] = 0
                if not session.radius_session_id and session_id:
                    defaults['radius_session_id'] = session_id
                if not session.radius_unique_session_id and unique_session_id:
                    defaults['radius_unique_session_id'] = unique_session_id
                if session.status == InternetSession.Status.CLOSED:
                    defaults['status'] = InternetSession.Status.CLOSED
            for field, value in defaults.items():
                setattr(session, field, value)
            session.save(update_fields=list(defaults.keys()))
        router.last_radius_activity_at = now
        router.save(update_fields=['last_radius_activity_at', 'updated_at'])
        transaction.on_commit(lambda: _publish_usage_update(session))
    return True
