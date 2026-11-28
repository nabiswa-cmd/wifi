from django.core.management.base import BaseCommand, CommandError

from apps.mikrotik.models import MikroTikRouter, MikroTikProfile
from apps.packages.models import InternetPackage
from apps.tenants.models import Tenant

NEW_PLAN = [
    (30,    5,   '30 Minutes'),
    (60,    10,  '1 Hour'),
    (180,   15,  '3 Hours'),
    (720,   25,  '12 Hours'),
    (1440,  35,  '24 Hours'),
    (2880,  70,  '2 Days'),
    (4320,  105, '3 Days'),
    (7200,  180, '5 Days'),
    (10080, 200, '7 Days'),
    (21600, 300, '15 Days'),
    (43200, 450, '30 Days'),
]


def to_duration(minutes):
    if minutes % 1440 == 0:
        return minutes // 1440, InternetPackage.DurationUnit.DAYS
    if minutes % 60 == 0:
        return minutes // 60, InternetPackage.DurationUnit.HOURS
    return minutes, InternetPackage.DurationUnit.MINUTES


def package_minutes(pkg):
    return pkg.duration * {'MINUTES': 1, 'HOURS': 60, 'DAYS': 1440}[pkg.duration_unit]


def profile_minutes(session_timeout):
    unit = session_timeout[-1]
    value = int(session_timeout[:-1])
    return value * {'m': 1, 'h': 60, 'd': 1440}[unit]


class Command(BaseCommand):
    help = 'Apply the new package pricing plan.'

    def add_arguments(self, parser):
        parser.add_argument('--tenant-id', type=int, help='Tenant whose package pricing should be updated.')
        parser.add_argument('--router-id', type=int, help='Router whose profiles should be linked.')

    def handle(self, *args, **options):
        if options['tenant_id']:
            tenant = Tenant.objects.exclude(status=Tenant.Status.CLOSED).filter(pk=options['tenant_id']).first()
        else:
            tenants = list(Tenant.objects.exclude(status=Tenant.Status.CLOSED)[:2])
            if len(tenants) > 1:
                raise CommandError('Multiple tenants exist. Pass --tenant-id to select one.')
            tenant = tenants[0] if tenants else None
        if not tenant:
            raise CommandError('No tenant found. Pass a valid --tenant-id.')

        if options['router_id']:
            router = MikroTikRouter.objects.filter(pk=options['router_id'], tenant=tenant).first()
            if not router:
                raise CommandError('The selected router does not belong to the selected tenant.')
        else:
            active_routers = list(MikroTikRouter.objects.filter(tenant=tenant, is_active=True)[:2])
            router = active_routers[0] if len(active_routers) == 1 else None
            if len(active_routers) > 1:
                self.stdout.write(self.style.WARNING(
                    'Multiple active routers exist; pass --router-id to link profiles. '
                    'Existing package mappings will be preserved.'
                ))
        keep_minutes = {m for m, _, _ in NEW_PLAN}

        for minutes, price, label in NEW_PLAN:
            duration, unit = to_duration(minutes)
            existing = next(
                (p for p in InternetPackage.objects.filter(tenant=tenant) if package_minutes(p) == minutes),
                None,
            )
            target_router = router
            if (
                target_router is None and existing and existing.mikrotik_profile_id
                and existing.mikrotik_profile.router.tenant_id == tenant.id
            ):
                target_router = existing.mikrotik_profile.router
            profile = next(
                (
                    p for p in MikroTikProfile.objects.filter(
                        router=target_router,
                        service_type=MikroTikProfile.ServiceType.HOTSPOT,
                    )
                    if p.session_timeout and profile_minutes(p.session_timeout) == minutes
                ),
                None,
            ) if target_router else None

            if existing:
                existing.price = price
                existing.is_active = True
                existing_is_pppoe = bool(
                    existing.mikrotik_profile_id
                    and existing.mikrotik_profile.service_type == MikroTikProfile.ServiceType.PPPOE
                )
                if profile and not existing_is_pppoe:
                    existing.mikrotik_profile = profile
                existing.save(update_fields=['price', 'is_active', 'mikrotik_profile', 'updated_at'])
                self.stdout.write(f'  updated: {existing.name} -> KSh {price}')
            else:
                InternetPackage.objects.create(
                    tenant=tenant, name=label, price=price, duration=duration,
                    duration_unit=unit, mikrotik_profile=profile,
                )
                self.stdout.write(f'  created: {label} -> KSh {price}')

        deactivated = []
        for pkg in InternetPackage.objects.filter(tenant=tenant, is_active=True):
            if package_minutes(pkg) not in keep_minutes:
                pkg.is_active = False
                pkg.save(update_fields=['is_active', 'updated_at'])
                deactivated.append(pkg.name)
        if deactivated:
            self.stdout.write(self.style.WARNING(f'Deactivated (not in new plan): {", ".join(deactivated)}'))
        self.stdout.write(self.style.SUCCESS('Done.'))