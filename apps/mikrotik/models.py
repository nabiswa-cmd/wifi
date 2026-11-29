"""
MikroTik app: router config, profile mapping, and live session records
(Sections 13-17). No live data is ever faked (Section 36)  if a router
isn't reachable, connection_status just says so.
"""
from decimal import Decimal
import hashlib
import secrets
import uuid

from django.conf import settings
from django.db import models

from apps.tenants.managers import TenantScopedManager
from apps.tenants.fields import EncryptedTextField
from apps.tenants.models import TenantOwnedModel, TenantScopedModel


class MikroTikRouter(TenantScopedModel):
    class ConnectionStatus(models.TextChoices):
        UNKNOWN = 'UNKNOWN', 'Unknown'
        CONNECTED = 'CONNECTED', 'Connected'
        DISCONNECTED = 'DISCONNECTED', 'Disconnected'
        AUTH_FAILED = 'AUTH_FAILED', 'Authentication Failed'
        TIMEOUT = 'TIMEOUT', 'Timeout'
        ERROR = 'ERROR', 'Error'

    name = models.CharField(max_length=100)
    tenant = models.ForeignKey(
        'tenants.Tenant', on_delete=models.PROTECT, related_name='routers', default=1,
    )
    host = models.CharField(max_length=255, blank=True, help_text='IP address or hostname')
    api_port = models.PositiveIntegerField(default=8728)
    username = models.CharField(max_length=100, blank=True)
    # Never exposed to any serializer that reaches the frontend (Section 14).
    password = models.CharField(max_length=255, blank=True)
    agent_token_hash = models.CharField(max_length=64, blank=True, null=True, unique=True)
    use_ssl = models.BooleanField(default=False, help_text='Use the encrypted API port (normally 8729)')
    is_active = models.BooleanField(default=True)
    radius_nas_identifier = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    radius_shared_secret = EncryptedTextField(blank=True)
    radius_hotspot_password = EncryptedTextField(blank=True)
    radius_vpn_address = models.GenericIPAddressField(blank=True, null=True, unique=True, protocol='IPv4')
    radius_vpn_username = models.CharField(max_length=100, blank=True)
    radius_vpn_password = EncryptedTextField(blank=True)
    radius_wireguard_private_key = EncryptedTextField(blank=True)
    radius_wireguard_public_key = models.CharField(max_length=64, blank=True)
    last_radius_activity_at = models.DateTimeField(blank=True, null=True)

    last_connection_status = models.CharField(
        max_length=20, choices=ConnectionStatus.choices, default=ConnectionStatus.UNKNOWN
    )
    last_checked_at = models.DateTimeField(blank=True, null=True)

    # Pushed by the on-site agent on every heartbeat (Section 17: this is
    # the *live* view, kept separate from InternetSession's billing record).
    # Never written by anything except the agent's heartbeat call.
    cached_active_users = models.JSONField(default=list, blank=True)
    cached_active_sessions = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantScopedManager()

    class Meta:
        db_table = 'mikrotik_router'

    def __str__(self):
        return f'{self.name} ({self.host})'

    def issue_agent_token(self):
        token = secrets.token_urlsafe(32)
        self.agent_token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        return token

    @staticmethod
    def hash_agent_token(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()


class MikroTikSetup(TenantOwnedModel):
    class WanMode(models.TextChoices):
        DHCP = 'DHCP', 'Automatic DHCP'
        STATIC = 'STATIC', 'Static IP'

    class RouterOSVersion(models.TextChoices):
        V6 = '6', 'RouterOS 6'
        V7 = '7', 'RouterOS 7'

    class ServiceMode(models.TextChoices):
        HOTSPOT = 'HOTSPOT', 'Hotspot'
        PPPOE = 'PPPOE', 'PPPoE'
        BOTH = 'BOTH', 'Hotspot and PPPoE'

    class AccessBackend(models.TextChoices):
        RADIUS = 'RADIUS', 'Central RADIUS (recommended; no PC agent)'
        AGENT = 'AGENT', 'Legacy on-site agent (optional fallback)'

    router = models.OneToOneField(MikroTikRouter, on_delete=models.CASCADE, related_name='setup')
    routeros_version = models.CharField(max_length=1, choices=RouterOSVersion.choices, default=RouterOSVersion.V7)
    service_mode = models.CharField(max_length=10, choices=ServiceMode.choices, default=ServiceMode.HOTSPOT)
    access_backend = models.CharField(max_length=8, choices=AccessBackend.choices, default=AccessBackend.RADIUS)
    wan_mode = models.CharField(max_length=6, choices=WanMode.choices, default=WanMode.DHCP)
    wan_interface = models.CharField(max_length=64)
    wan_address = models.CharField(max_length=32, blank=True)
    wan_gateway = models.GenericIPAddressField(blank=True, null=True, protocol='IPv4')
    lan_interface = models.CharField(max_length=64)
    bridge_name = models.CharField(max_length=64, default='br-wifi')
    lan_address = models.CharField(max_length=32, default='10.20.0.1/24')
    dhcp_range = models.CharField(max_length=64, default='10.20.0.10-10.20.0.254')
    dns_servers = models.CharField(max_length=128, default='1.1.1.1,8.8.8.8')
    hotspot_dns_name = models.CharField(max_length=100, blank=True, default='wifi.example.net')
    pppoe_service_name = models.CharField(max_length=64, blank=True, default='logic-pppoe')
    pppoe_pool_range = models.CharField(max_length=64, blank=True, default='10.30.0.10-10.30.0.254')
    pppoe_local_address = models.CharField(max_length=32, default='10.30.0.1/24')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'mikrotik_setup'

    def __str__(self):
        return f'{self.router} setup'

class MikroTikProfile(TenantOwnedModel):
    """RouterOS profile mapping for a package's access service."""

    class ServiceType(models.TextChoices):
        HOTSPOT = 'HOTSPOT', 'Hotspot'
        PPPOE = 'PPPOE', 'PPPoE'

    router = models.ForeignKey(MikroTikRouter, on_delete=models.CASCADE, related_name='profiles')
    service_type = models.CharField(max_length=8, choices=ServiceType.choices, default=ServiceType.HOTSPOT)
    profile_name = models.CharField(max_length=100, help_text='Exact profile name as configured on the router')
    rate_limit = models.CharField(max_length=50, blank=True, help_text="e.g. '2M/5M'")
    session_timeout = models.CharField(max_length=20, blank=True, help_text="e.g. '01:00:00'")

    class Meta:
        db_table = 'mikrotik_profile'
        constraints = [
            models.UniqueConstraint(
                fields=['router', 'service_type', 'profile_name'],
                name='unique_router_service_profile',
            )
        ]

    def __str__(self):
        return f'{self.profile_name} ({self.service_type}) @ {self.router.name}'


class MikroTikJob(TenantOwnedModel):
    """
    A queued instruction for the on-site agent to execute against the
    real router over the LAN (see agent/agent.py). Django can never talk
    to the router directly (the router is on-site behind
    NAT)   this table is the bridge. RouterOSBackend below only ever
    writes rows here; only the agent ever marks them DONE/FAILED.
    """
    class JobType(models.TextChoices):
        CREATE_USER = 'CREATE_USER', 'Create hotspot user'
        DISCONNECT_USER = 'DISCONNECT_USER', 'Disconnect user'
        DISABLE_USER = 'DISABLE_USER', 'Disable hotspot user'
        DELETE_USER = 'DELETE_USER', 'Delete hotspot user'
        ACTIVATE_USER = 'ACTIVATE_USER', 'Re-enable hotspot user'
        UPDATE_USER = 'UPDATE_USER', 'Update hotspot user fields'
        SET_BANDWIDTH = 'SET_BANDWIDTH', 'Set bandwidth rate limit'
        SET_SESSION_TIMEOUT = 'SET_SESSION_TIMEOUT', 'Set session timeout'
        BYPASS_MAC = 'BYPASS_MAC', 'Grant a device internet without hotspot login'
        UNBYPASS_MAC = 'UNBYPASS_MAC', 'Revoke a bypassed device'
        CREATE_PPPOE_SECRET = 'CREATE_PPPOE_SECRET', 'Create PPPoE subscriber'
        DISABLE_PPPOE_SECRET = 'DISABLE_PPPOE_SECRET', 'Disable PPPoE subscriber'
        ACTIVATE_PPPOE_SECRET = 'ACTIVATE_PPPOE_SECRET', 'Re-enable PPPoE subscriber'
        DELETE_PPPOE_SECRET = 'DELETE_PPPOE_SECRET', 'Delete PPPoE subscriber'
        DISCONNECT_PPPOE_USER = 'DISCONNECT_PPPOE_USER', 'Disconnect PPPoE subscriber'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        DONE = 'DONE', 'Done'
        FAILED = 'FAILED', 'Failed'

    router = models.ForeignKey(MikroTikRouter, on_delete=models.CASCADE, related_name='jobs')
    job_type = models.CharField(max_length=32, choices=JobType.choices)
    payload = models.JSONField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    result_detail = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = 'mikrotik_job'
        indexes = [models.Index(fields=['router', 'status'])]

    def __str__(self):
        return f'{self.job_type} ({self.status}) @ {self.router.name}'


class MikroTikRadiusAccount(TenantOwnedModel):
    class ServiceType(models.TextChoices):
        HOTSPOT = 'HOTSPOT', 'Hotspot'
        PPPOE = 'PPPOE', 'PPPoE'

    router = models.ForeignKey(MikroTikRouter, on_delete=models.CASCADE, related_name='radius_accounts')
    service_type = models.CharField(max_length=8, choices=ServiceType.choices)
    username = models.CharField(max_length=100)
    password = EncryptedTextField()
    subscription = models.ForeignKey(
        'billing.Subscription', on_delete=models.CASCADE, related_name='radius_accounts',
    )
    profile_name = models.CharField(max_length=100, blank=True)
    rate_limit = models.CharField(max_length=50, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    is_enabled = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'mikrotik_radiusaccount'
        constraints = [
            models.UniqueConstraint(
                fields=['router', 'service_type', 'username'],
                name='unique_router_radius_account',
            ),
        ]
        indexes = [models.Index(fields=['router', 'is_enabled', 'expires_at'])]

    def __str__(self):
        return f'{self.username} ({self.service_type}) @ {self.router.name}'


class InternetSession(TenantOwnedModel):
    """
    Database record of a session. Deliberately separate from whatever
    MikroTik reports live (Section 17): this table is the historical/billing
    record; `apps.mikrotik.services.MikroTikService.get_active_sessions()`
    is the live view, and the two are shown side by side, never merged into
    fabricated 'live' data.
    """
    customer = models.ForeignKey('customers.Customer', on_delete=models.CASCADE, related_name='sessions')
    subscription = models.ForeignKey(
        'billing.Subscription', on_delete=models.SET_NULL, null=True, blank=True, related_name='sessions'
    )
    # The actual ownership boundary for "whose device is this"  a
    # Subscription can be shared by several renewal payments (EXTEND
    # behavior), so it's NOT safe to use for device scoping. A specific
    # Payment always belongs to exactly one M-Pesa code.
    payment = models.ForeignKey(
        'billing.Payment', on_delete=models.SET_NULL, null=True, blank=True, related_name='sessions'
    )
    voucher = models.ForeignKey(
        'vouchers.Voucher', on_delete=models.SET_NULL, null=True, blank=True, related_name='sessions'
    )
    router = models.ForeignKey(MikroTikRouter, on_delete=models.SET_NULL, null=True, related_name='sessions')

    radius_session_id = models.CharField(max_length=128, blank=True)
    radius_unique_session_id = models.CharField(max_length=128, blank=True)
    mikrotik_username = models.CharField(max_length=64, blank=True)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    mac_address = models.CharField(max_length=17, blank=True)

    login_time = models.DateTimeField(blank=True, null=True)
    logout_time = models.DateTimeField(blank=True, null=True)
    bytes_uploaded = models.BigIntegerField(default=0)
    bytes_downloaded = models.BigIntegerField(default=0)
    # FUP monitoring (apps/billing/fup.py). bytes_* above are the accumulated totals;
    # last_counter_* remember the router's own running counters at the previous sample so
    # only the DIFFERENCE is added each time. NULL = never sampled yet.
    last_counter_in = models.BigIntegerField(blank=True, null=True)
    last_counter_out = models.BigIntegerField(blank=True, null=True)
    last_accounting_input_octets = models.BigIntegerField(blank=True, null=True)
    last_accounting_output_octets = models.BigIntegerField(blank=True, null=True)
    last_accounting_at = models.DateTimeField(blank=True, null=True)
    upload_rate_bps = models.PositiveBigIntegerField(default=0)
    download_rate_bps = models.PositiveBigIntegerField(default=0)
    # Last time the router's own host table listed this device (NOT inferred from billing data).
    last_usage_at = models.DateTimeField(blank=True, null=True)

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        CLOSED = 'CLOSED', 'Closed'

    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)

    class Meta:
        db_table = 'mikrotik_internetsession'
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['tenant', 'status', 'last_usage_at']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['router', 'radius_session_id'],
                condition=models.Q(radius_session_id__gt='') & models.Q(radius_unique_session_id=''),
                name='unique_router_radius_session_fallback',
            ),
            models.UniqueConstraint(
                fields=['router', 'radius_unique_session_id'],
                condition=~models.Q(radius_unique_session_id=''),
                name='unique_router_radius_unique_session',
            ),
        ]

    def __str__(self):
        return f'{self.customer} session ({self.status})'
