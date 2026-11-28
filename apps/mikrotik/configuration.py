import ipaddress

from django.core.exceptions import ValidationError

from .models import MikroTikSetup


def _quote(value):
    value = str(value)
    if any(character in value for character in ('\r', '\n', '\0')):
        raise ValidationError('RouterOS command values cannot contain line breaks or null characters.')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def generate_setup_script(router, setup):
    if setup.router_id != router.id:
        raise ValidationError('The configuration does not belong to this router.')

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
        f'/system identity set name={_quote(router.name)}',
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
            f'hotspot-address={_quote(str(lan.ip))} dns-name={_quote(setup.hotspot_dns_name)}',
            f'/ip hotspot add name="logic-hotspot" interface={bridge} '
            f'address-pool={_quote(dhcp_pool_name)} profile="logic-hotspot-profile" disabled=no',
        ])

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
