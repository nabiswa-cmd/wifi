import base64
import html
import ipaddress
import re
import secrets
import uuid
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from .models import MikroTikRouter, MikroTikSetup


def _quote(value):
    value = str(value)
    if any(character in value for character in ('\r', '\n', '\0')):
        raise ValidationError('RouterOS command values cannot contain line breaks or null characters.')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def prepare_radius_identity(router, routeros_version):
    if not router.pk:
        raise ValidationError('Save the router before preparing its RADIUS identity.')

    try:
        network = ipaddress.ip_network(settings.MIKROTIK_VPN_SUBNET, strict=True)
        server_ip = ipaddress.ip_address(settings.MIKROTIK_RADIUS_SERVER_IP)
    except ValueError as exc:
        raise ValidationError('Configure a valid private RADIUS server IP and VPN subnet first.') from exc
    if network.version != 4 or server_ip not in network:
        raise ValidationError('The RADIUS server IP must be inside the configured IPv4 VPN subnet.')

    with transaction.atomic():
        router = MikroTikRouter.objects.select_for_update().get(pk=router.pk)
        if not router.radius_vpn_address:
            used = set(
                MikroTikRouter._base_manager.exclude(pk=router.pk)
                .exclude(radius_vpn_address__isnull=True)
                .values_list('radius_vpn_address', flat=True)
            )
            router_ip = next(
                (
                    address for address in network.hosts()
                    if address != server_ip and str(address) not in used
                ),
                None,
            )
            if router_ip is None:
                raise ValidationError('The configured VPN subnet has no free router addresses.')
            router.radius_vpn_address = str(router_ip)

        if not router.radius_shared_secret:
            router.radius_shared_secret = secrets.token_urlsafe(48)
        if not router.radius_hotspot_password:
            router.radius_hotspot_password = secrets.token_urlsafe(32)
        if routeros_version == MikroTikSetup.RouterOSVersion.V7:
            if not router.radius_wireguard_private_key:
                private_bytes = secrets.token_bytes(32)
                private_key = X25519PrivateKey.from_private_bytes(private_bytes)
                public_bytes = private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                router.radius_wireguard_private_key = base64.b64encode(private_bytes).decode('ascii')
                router.radius_wireguard_public_key = base64.b64encode(public_bytes).decode('ascii')
        elif not router.radius_vpn_username:
            router.radius_vpn_username = f'logicisp-{uuid.uuid4().hex}'
            router.radius_vpn_password = secrets.token_urlsafe(32)

        router.save(update_fields=[
            'radius_vpn_address',
            'radius_shared_secret',
            'radius_hotspot_password',
            'radius_vpn_username',
            'radius_vpn_password',
            'radius_wireguard_private_key',
            'radius_wireguard_public_key',
            'updated_at',
        ])
    return router


def _radius_commands(router, setup):
    required_settings = (
        settings.MIKROTIK_RADIUS_API_TOKEN,
        settings.MIKROTIK_RADIUS_SERVER_IP,
        settings.MIKROTIK_VPN_ENDPOINT,
    )
    if not all(required_settings):
        raise ValidationError('Configure the RADIUS API token, VPN endpoint, and RADIUS server IP on the VPS.')
    if not router.radius_vpn_address or not router.radius_shared_secret:
        raise ValidationError('Prepare this router’s private RADIUS identity before generating commands.')

    server_ip = ipaddress.ip_address(settings.MIKROTIK_RADIUS_SERVER_IP)
    endpoint = settings.MIKROTIK_VPN_ENDPOINT.strip()
    try:
        ipaddress.ip_address(endpoint)
    except ValueError:
        if not re.fullmatch(r'(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', endpoint):
            raise ValidationError('Configure the VPN endpoint as a hostname or IP address, without a scheme or port.')
    if not 1 <= settings.MIKROTIK_WIREGUARD_PORT <= 65535:
        raise ValidationError('The WireGuard endpoint port must be between 1 and 65535.')
    if setup.routeros_version == MikroTikSetup.RouterOSVersion.V7:
        if not settings.MIKROTIK_WIREGUARD_PUBLIC_KEY or not router.radius_wireguard_private_key:
            raise ValidationError('Configure the WireGuard server public key and prepare this router’s keys.')
        try:
            server_public_key = base64.b64decode(
                settings.MIKROTIK_WIREGUARD_PUBLIC_KEY,
                validate=True,
            )
        except (ValueError, TypeError) as exc:
            raise ValidationError('The WireGuard server public key must be a base64-encoded 32-byte key.') from exc
        if len(server_public_key) != 32:
            raise ValidationError('The WireGuard server public key must be a base64-encoded 32-byte key.')
        vpn_commands = [
            '/interface wireguard add name="logicisp-vpn" '
            f'private-key={_quote(router.radius_wireguard_private_key)} '
            'comment="LOGIC ISP private RADIUS tunnel"',
            f'/ip address add address={_quote(f"{router.radius_vpn_address}/32")} interface="logicisp-vpn"',
            '/interface wireguard peers add interface="logicisp-vpn" '
            f'public-key={_quote(settings.MIKROTIK_WIREGUARD_PUBLIC_KEY)} '
            f'endpoint-address={_quote(endpoint)} '
            f'endpoint-port={settings.MIKROTIK_WIREGUARD_PORT} '
            f'allowed-address={_quote(f"{server_ip}/32")} persistent-keepalive=25',
            f'/ip route add dst-address={_quote(f"{server_ip}/32")} gateway="logicisp-vpn"',
        ]
    else:
        if not settings.MIKROTIK_V6_IPSEC_SECRET or not router.radius_vpn_username:
            raise ValidationError('Configure the RouterOS 6 L2TP/IPsec secret and prepare this router’s VPN credentials.')
        vpn_commands = [
            '/interface l2tp-client add name="logicisp-vpn" '
            f'connect-to={_quote(endpoint)} '
            f'user={_quote(router.radius_vpn_username)} '
            f'password={_quote(router.radius_vpn_password)} '
            f'ipsec-secret={_quote(settings.MIKROTIK_V6_IPSEC_SECRET)} '
            'use-ipsec=yes add-default-route=no use-peer-dns=no disabled=no',
            f'/ip route add dst-address={_quote(f"{server_ip}/32")} gateway="logicisp-vpn"',
        ]

    services = []
    if setup.service_mode in (MikroTikSetup.ServiceMode.HOTSPOT, MikroTikSetup.ServiceMode.BOTH):
        services.append('hotspot')
    if setup.service_mode in (MikroTikSetup.ServiceMode.PPPOE, MikroTikSetup.ServiceMode.BOTH):
        services.append('ppp')
    radius_commands = [
        '/radius add '
        f'service={",".join(services)} '
        f'address={_quote(str(server_ip))} '
        f'src-address={_quote(str(router.radius_vpn_address))} '
        f'secret={_quote(router.radius_shared_secret)} '
        'authentication-port=1812 accounting-port=1813 timeout=3s',
    ]
    if 'hotspot' in services:
        radius_commands.append(
            '/ip hotspot profile set [find name="logic-hotspot-profile"] '
            'use-radius=yes login-by=mac,http-chap '
            'radius-accounting=yes radius-interim-update=5m '
            'mac-auth-mode=mac-as-username '
            f'mac-auth-password={_quote(router.radius_hotspot_password)}'
        )
    if 'ppp' in services:
        radius_commands.append('/ppp aaa set use-radius=yes accounting=yes interim-update=5m')

    return vpn_commands + radius_commands


def generate_setup_script(router, setup, portal_host=''):
    if setup.router_id != router.id:
        raise ValidationError('The configuration does not belong to this router.')
    if portal_host and not re.fullmatch(
        r'(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?',
        portal_host,
    ):
        raise ValidationError('The customer portal host must be a hostname without a scheme or port.')

    lan = ipaddress.ip_interface(setup.lan_address)
    dhcp_pool_name = 'logic-dhcp-pool'
    bridge = _quote(setup.bridge_name)
    wan = _quote(setup.wan_interface)
    lan_interface = _quote(setup.lan_interface)
    commands = [
        '# LOGIC ISP MikroTik setup preview',
        '# Review each interface and existing configuration before pasting.',
        '# This script does not reset or erase the router.',
        '# Back up the router first: /export file=before-logic-setup',
        f'# Generated for RouterOS {setup.routeros_version}. Do not rerun without checking for existing resources.',
        '',
        f'/system identity set name={_quote(f"logicisp-{router.radius_nas_identifier.hex}" if setup.access_backend == MikroTikSetup.AccessBackend.RADIUS else router.name)}',
        f'/interface bridge add name={bridge} comment="LOGIC ISP managed LAN"',
        f'/interface bridge port add bridge={bridge} interface={lan_interface}',
        f'/ip address add address={_quote(setup.lan_address)} interface={bridge}',
    ]

    if setup.wan_mode == MikroTikSetup.WanMode.DHCP:
        commands.append(
            f'/ip dhcp-client add interface={wan} add-default-route=yes use-peer-dns=no disabled=no'
        )
    else:
        commands.extend([
            f'/ip address add address={_quote(setup.wan_address)} interface={wan}',
            f'/ip route add dst-address=0.0.0.0/0 gateway={_quote(setup.wan_gateway)}',
        ])

    commands.extend([
        f'/ip pool add name={_quote(dhcp_pool_name)} ranges={_quote(setup.dhcp_range)}',
        f'/ip dhcp-server network add address={_quote(str(lan.network))} '
        f'gateway={_quote(str(lan.ip))} dns-server={_quote(setup.dns_servers)}',
        f'/ip dhcp-server add name="logic-dhcp" interface={bridge} '
        f'address-pool={_quote(dhcp_pool_name)} disabled=no',
        f'/ip dns set servers={_quote(setup.dns_servers)} allow-remote-requests=yes',
        f'/ip firewall nat add chain=srcnat out-interface={wan} action=masquerade '
        'comment="LOGIC ISP managed LAN NAT"',
    ])

    if setup.service_mode in (MikroTikSetup.ServiceMode.HOTSPOT, MikroTikSetup.ServiceMode.BOTH):
        commands.extend([
            f'/ip hotspot profile add name="logic-hotspot-profile" '
            f'hotspot-address={_quote(str(lan.ip))} dns-name={_quote(setup.hotspot_dns_name)} '
            'html-directory="hotspot"',
            f'/ip hotspot add name="logic-hotspot" interface={bridge} '
            f'address-pool={_quote(dhcp_pool_name)} profile="logic-hotspot-profile" disabled=no',
        ])
        if portal_host:
            commands.append(
                f'/ip hotspot walled-garden add dst-host={_quote(portal_host)} '
                'action=allow comment="LOGIC ISP tenant customer portal"'
            )

    if setup.service_mode in (MikroTikSetup.ServiceMode.PPPOE, MikroTikSetup.ServiceMode.BOTH):
        pppoe_local = ipaddress.ip_interface(setup.pppoe_local_address).ip
        commands.extend([
            f'/ip pool add name="logic-pppoe-pool" ranges={_quote(setup.pppoe_pool_range)}',
            f'/ppp profile add name="logic-pppoe-profile" '
            f'local-address={_quote(str(pppoe_local))} remote-address="logic-pppoe-pool"',
            f'/interface pppoe-server server add interface={bridge} '
            f'service-name={_quote(setup.pppoe_service_name)} '
            'default-profile="logic-pppoe-profile" disabled=no',
        ])

    if setup.access_backend == MikroTikSetup.AccessBackend.RADIUS:
        commands.extend([''] + _radius_commands(router, setup))
        commands.extend([
            '/ip service set api disabled=yes',
            '/ip service set api-ssl disabled=yes',
        ])
    else:
        api_command = 'api-ssl' if router.use_ssl else 'api'
        commands.append(
            f'/ip service set {api_command} port={router.api_port} '
            f'address={_quote(str(lan.network))} disabled=no'
        )
        if router.use_ssl:
            commands.append('/ip service set api disabled=yes')

    commands.extend([
        '',
        '# Verify interfaces, DHCP leases, DNS, NAT, and Hotspot/PPPoE service before enabling customers.',
        '# Do not paste these commands into a production router without reviewing conflicts.',
    ])
    return '\n'.join(commands)


def generate_hotspot_login_page(portal_url):
    parsed = urlsplit(portal_url)
    if (
        parsed.scheme not in ('http', 'https')
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.port
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise ValidationError('The captive portal URL must be a tenant website origin.')

    action = html.escape(f'{parsed.scheme}://{parsed.netloc}/', quote=True)
    return (
        '<!doctype html>\n'
        '<html lang="en">\n'
        '<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Opening Wi-Fi packages</title></head>\n'
        '<body>\n'
        '<p>Opening your internet provider\\'s Wi-Fi packages...</p>\n'
        f'<form id="portal" action="{action}" method="get">\n'
        '<input type="hidden" name="mac" value="$(mac)">\n'
        '<input type="hidden" name="link" value="$(link-login-only)">\n'
        '</form>\n'
        '<script>document.getElementById("portal").submit();</script>\n'
        '<noscript><button form="portal">Continue</button></noscript>\n'
        '</body>\n'
        '</html>\n'
    )
