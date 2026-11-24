import ipaddress
import re

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError

from .models import MikroTikRouter, MikroTikSetup


SAFE_ROUTEROS_NAME = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')
SAFE_HOSTNAME = re.compile(r'^[A-Za-z0-9.-]{1,100}$')
SAFE_ROUTER_HOST = re.compile(r'^[A-Za-z0-9.:-]{1,255}$')


def _ip_range(value, field_name):
    try:
        start, end = (ipaddress.ip_address(part.strip()) for part in value.split('-', 1))
    except (ValueError, AttributeError):
        raise ValidationError(f'Enter an IPv4 start-end range for {field_name}.')
    if start.version != 4 or end.version != 4 or start > end:
        raise ValidationError(f'Enter a valid IPv4 range for {field_name}.')
    return start, end


class MikroTikRouterForm(forms.ModelForm):
    password = forms.CharField(
        required=False,
        strip=False,
        widget=forms.PasswordInput(render_value=False),
        help_text='Router API password. Leave blank when editing to keep the current password.',
    )

    class Meta:
        model = MikroTikRouter
        fields = ('name', 'host', 'api_port', 'username', 'password', 'use_ssl', 'is_active')

    def __init__(self, *args, access_backend=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.access_backend = (
            access_backend
            or self.data.get('access_backend')
            or MikroTikSetup.AccessBackend.RADIUS
        )
        radius_mode = self.access_backend == MikroTikSetup.AccessBackend.RADIUS
        self.fields['host'].required = not radius_mode
        self.fields['username'].required = not radius_mode
        self.fields['password'].required = not radius_mode and not self.instance.pk
        self.fields['host'].help_text = 'Legacy agent only; central RADIUS uses the private VPN tunnel.'
        self.fields['api_port'].help_text = 'Legacy agent only: defaults are 8728 (API) and 8729 (API-SSL).'
        self.fields['username'].help_text = (
            'Legacy agent only. Use a dedicated RouterOS account with read, write, and api policies. The preview '
            'does not create or change router users.'
        )
        self.fields['use_ssl'].help_text = 'Legacy agent only; use API-SSL only when its service and certificate are configured.'

    def clean(self):
        cleaned = super().clean()
        name = cleaned.get('name', '')
        host = cleaned.get('host', '').strip()
        cleaned['host'] = host
        if any(character in name for character in ('\r', '\n', '\0')):
            self.add_error('name', 'Router name cannot contain line breaks or null characters.')
        radius_mode = self.access_backend == MikroTikSetup.AccessBackend.RADIUS
        if host and not SAFE_ROUTER_HOST.fullmatch(host):
            self.add_error('host', 'Enter a valid IP address or hostname without a scheme, port, or path.')
        elif not host and not radius_mode:
            self.add_error('host', 'Enter the router LAN address for the on-site agent.')
        api_port = cleaned.get('api_port')
        if api_port is not None and not 1 <= api_port <= 65535:
            self.add_error('api_port', 'Enter a TCP port from 1 to 65535.')
        username = cleaned.get('username', '')
        if username and not SAFE_ROUTEROS_NAME.fullmatch(username):
            self.add_error('username', 'Use a valid RouterOS username (letters, numbers, dot, dash, underscore, or colon).')
        elif not username and not radius_mode:
            self.add_error('username', 'Enter the RouterOS API username for the on-site agent.')
        if not radius_mode and not self.instance.pk and not cleaned.get('password'):
            self.add_error('password', 'Enter the router API password.')
        return cleaned

    def save(self, commit=True):
        existing_password = self.instance.password if self.instance.pk else ''
        router = super().save(commit=False)
        router.password = self.cleaned_data.get('password') or existing_password
        if commit:
            router.save()
            self.save_m2m()
        return router


class MikroTikSetupForm(forms.ModelForm):
    class Meta:
        model = MikroTikSetup
        exclude = ('router', 'updated_at', 'tenant')
        widgets = {
            'wan_gateway': forms.TextInput(attrs={'placeholder': '192.168.1.1'}),
            'lan_address': forms.TextInput(attrs={'placeholder': '10.20.0.1/24'}),
            'dhcp_range': forms.TextInput(attrs={'placeholder': '10.20.0.10-10.20.0.254'}),
            'pppoe_pool_range': forms.TextInput(attrs={'placeholder': '10.30.0.10-10.30.0.254'}),
            'pppoe_local_address': forms.TextInput(attrs={'placeholder': '10.30.0.1/24'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound and not self.instance.pk:
            if not self.initial.get('wan_interface'):
                self.initial['wan_interface'] = 'ether1'
            if not self.initial.get('lan_interface'):
                self.initial['lan_interface'] = 'ether2'
            self.initial['hotspot_dns_name'] = 'login.hotspot'
        self.fields['wan_interface'].help_text = (
            'Suggested on many MikroTik models: ether1. Confirm the actual port name with /interface print.'
        )
        self.fields['lan_interface'].help_text = (
            'Suggested on many MikroTik models: ether2. Connect your customer switch or access point here; '
            'confirm the actual port name with /interface print.'
        )
        self.fields['wan_mode'].help_text = (
            'Use Automatic DHCP when the modem/ISP provides an address automatically. Choose Static IP only '
            'when your ISP gave you a fixed address and gateway.'
        )
        self.fields['wan_address'].help_text = (
            'Only for Static IP mode. Leave blank when WAN mode is Automatic DHCP.'
        )
        self.fields['wan_gateway'].help_text = (
            'Only for Static IP mode. Leave blank when WAN mode is Automatic DHCP.'
        )
        self.fields['hotspot_dns_name'].help_text = (
            'Router-local Hotspot name, not your tenant website. The suggested login.hotspot is fine for a new setup.'
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('access_backend') == MikroTikSetup.AccessBackend.RADIUS:
            required = (
                settings.MIKROTIK_RADIUS_API_TOKEN,
                settings.MIKROTIK_RADIUS_SERVER_IP,
                settings.MIKROTIK_VPN_ENDPOINT,
            )
            if not all(required):
                self.add_error(
                    'access_backend',
                    'Central RADIUS is not ready. Configure the private RADIUS API token, server IP, and VPN endpoint on the VPS.',
                )
            version = cleaned.get('routeros_version')
            if version == MikroTikSetup.RouterOSVersion.V6:
                self.add_error(
                    'access_backend',
                    'RouterOS 6 uses the on-site agent so no separate L2TP/IPsec server is required. '
                    'Choose the on-site agent for this router.',
                )
            elif version == MikroTikSetup.RouterOSVersion.V7 and not settings.MIKROTIK_WIREGUARD_PUBLIC_KEY:
                self.add_error(
                    'access_backend',
                    'Configure the WireGuard server public key on the VPS before selecting RouterOS 7 RADIUS.',
                )
        wan = cleaned.get('wan_interface', '').strip()
        lan = cleaned.get('lan_interface', '').strip()
        bridge = cleaned.get('bridge_name', '').strip()
        cleaned['wan_interface'] = wan
        cleaned['lan_interface'] = lan
        cleaned['bridge_name'] = bridge
        if not SAFE_ROUTEROS_NAME.fullmatch(wan):
            self.add_error('wan_interface', 'Use the exact RouterOS interface name (letters, numbers, dot, dash, underscore).')
        if not SAFE_ROUTEROS_NAME.fullmatch(lan):
            self.add_error('lan_interface', 'Use the exact RouterOS interface name (letters, numbers, dot, dash, underscore).')
        if wan and lan and wan == lan:
            self.add_error('lan_interface', 'WAN and LAN must use different interfaces.')
        if not SAFE_ROUTEROS_NAME.fullmatch(bridge):
            self.add_error('bridge_name', 'Use a simple RouterOS bridge name (letters, numbers, dot, dash, underscore).')

        try:
            lan_interface = ipaddress.ip_interface(cleaned.get('lan_address', ''))
            if lan_interface.version != 4:
                raise ValueError
            lan_network = lan_interface.network
            if lan_interface.ip in (lan_network.network_address, lan_network.broadcast_address):
                raise ValueError
        except ValueError:
            self.add_error('lan_address', 'Enter a valid IPv4 interface address, for example 10.20.0.1/24.')
            lan_network = None

        dhcp_range = cleaned.get('dhcp_range', '')
        if dhcp_range and lan_network:
            try:
                start, end = _ip_range(dhcp_range, 'DHCP pool')
            except ValidationError as exc:
                self.add_error('dhcp_range', exc)
            else:
                if (
                    start not in lan_network or end not in lan_network
                    or start <= lan_interface.ip <= end
                    or start == lan_network.network_address
                    or end == lan_network.broadcast_address
                ):
                    self.add_error('dhcp_range', 'The DHCP range must be inside the LAN subnet and exclude the router, network, and broadcast addresses.')

        dns_servers = cleaned.get('dns_servers', '')
        try:
            dns_ips = [ipaddress.ip_address(part.strip()) for part in dns_servers.split(',') if part.strip()]
            if not dns_ips or any(address.version != 4 for address in dns_ips):
                raise ValueError
        except ValueError:
            self.add_error('dns_servers', 'Enter one or more comma-separated IPv4 DNS server addresses.')

        if cleaned.get('wan_mode') == MikroTikSetup.WanMode.STATIC:
            try:
                wan_address = ipaddress.ip_interface(cleaned.get('wan_address', ''))
                gateway = ipaddress.ip_address(cleaned.get('wan_gateway', ''))
                if wan_address.version != 4 or gateway not in wan_address.network:
                    raise ValueError
            except ValueError:
                self.add_error('wan_address', 'Static WAN requires an IPv4 CIDR address and gateway in the same subnet.')
        else:
            cleaned['wan_address'] = ''
            cleaned['wan_gateway'] = None

        if cleaned.get('service_mode') in (MikroTikSetup.ServiceMode.HOTSPOT, MikroTikSetup.ServiceMode.BOTH):
            dns_name = cleaned.get('hotspot_dns_name', '')
            if not SAFE_HOSTNAME.fullmatch(dns_name) or '.' not in dns_name:
                self.add_error('hotspot_dns_name', 'Enter a hotspot DNS name such as wifi.example.net.')

        if cleaned.get('service_mode') in (MikroTikSetup.ServiceMode.PPPOE, MikroTikSetup.ServiceMode.BOTH):
            service_name = cleaned.get('pppoe_service_name', '')
            if not SAFE_ROUTEROS_NAME.fullmatch(service_name):
                self.add_error('pppoe_service_name', 'Use a simple PPPoE service name.')
            try:
                pool_start, pool_end = _ip_range(cleaned.get('pppoe_pool_range', ''), 'PPPoE pool')
            except ValidationError as exc:
                self.add_error('pppoe_pool_range', exc)
            else:
                pppoe_interface = None
                try:
                    pppoe_interface = ipaddress.ip_interface(cleaned.get('pppoe_local_address', ''))
                    if (
                        pppoe_interface.version != 4
                        or pppoe_interface.ip in (
                            pppoe_interface.network.network_address,
                            pppoe_interface.network.broadcast_address,
                        )
                        or pool_start <= pppoe_interface.ip <= pool_end
                        or pool_start not in pppoe_interface.network
                        or pool_end not in pppoe_interface.network
                    ):
                        self.add_error('pppoe_local_address', 'Enter a valid PPPoE IPv4 interface address and subnet containing the client pool, with a different local address.')
                except ValueError:
                    self.add_error('pppoe_local_address', 'Enter a PPPoE IPv4 interface address such as 10.30.0.1/24.')
                if lan_network and (
                    pool_start in lan_network or pool_end in lan_network
                    or (
                        pppoe_interface
                        and pppoe_interface.version == 4
                        and pppoe_interface.network.overlaps(lan_network)
                    )
                ):
                    self.add_error('pppoe_pool_range', 'The PPPoE client pool must not overlap the LAN subnet.')

        return cleaned
