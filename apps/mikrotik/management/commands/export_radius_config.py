import os
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.mikrotik.models import MikroTikRouter, MikroTikSetup


def _write_private_file(directory, name, content):
    destination = directory / name
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=directory,
            prefix=f'.{name}.',
            delete=False,
        ) as output:
            temp_path = Path(output.name)
            output.write(content)
        os.chmod(temp_path, 0o640)
        temp_path.replace(destination)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


class Command(BaseCommand):
    help = 'Export private WireGuard peers, FreeRADIUS clients, and RouterOS 6 L2TP credentials.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--directory',
            required=True,
            help='Private directory group-readable only by the app and FreeRADIUS service.',
        )

    def handle(self, *args, **options):
        directory = Path(options['directory']).expanduser().resolve()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CommandError(f'Could not create configuration directory {directory}: {exc}') from exc

        routers = list(
            MikroTikRouter._base_manager.filter(
                is_active=True,
                setup__access_backend=MikroTikSetup.AccessBackend.RADIUS,
            ).select_related('setup').order_by('pk')
        )
        wireguard_peers = []
        radius_clients = []
        l2tp_secrets = []
        for router in routers:
            if not router.radius_vpn_address or not router.radius_shared_secret:
                raise CommandError(f'Router {router.name!r} is missing its RADIUS identity; save its setup first.')

            shortname = router.radius_nas_identifier.hex
            radius_clients.append(
                f'client {shortname} {{\n'
                f'    ipaddr = {router.radius_vpn_address}\n'
                f'    secret = "{router.radius_shared_secret}"\n'
                f'    shortname = {shortname}\n'
                f'    nas_type = mikrotik\n'
                '}\n'
            )
            if router.setup.routeros_version == MikroTikSetup.RouterOSVersion.V7:
                if not router.radius_wireguard_public_key:
                    raise CommandError(f'Router {router.name!r} is missing its WireGuard public key.')
                wireguard_peers.append(
                    f'# {shortname}\n'
                    '[Peer]\n'
                    f'PublicKey = {router.radius_wireguard_public_key}\n'
                    f'AllowedIPs = {router.radius_vpn_address}/32\n'
                )
            else:
                if not router.radius_vpn_username or not router.radius_vpn_password:
                    raise CommandError(f'Router {router.name!r} is missing its L2TP credentials.')
                l2tp_secrets.append(
                    f'{router.radius_vpn_username}\t*\t{router.radius_vpn_password}\t{router.radius_vpn_address}\n'
                )

        try:
            _write_private_file(directory, 'clients.conf', '\n'.join(radius_clients))
            _write_private_file(directory, 'wireguard-peers.conf', '\n'.join(wireguard_peers))
            _write_private_file(directory, 'l2tp-secrets', ''.join(l2tp_secrets))
        except OSError as exc:
            raise CommandError(f'Could not write RADIUS configuration files: {exc}') from exc

        self.stdout.write(self.style.SUCCESS(
            f'Exported private RADIUS configuration for {len(routers)} router(s) to {directory}.'
        ))
