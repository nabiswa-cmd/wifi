from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.tenants.models import TenantSignupVerification


class Command(BaseCommand):
    help = 'Remove expired, unverified tenant signup records.'

    def handle(self, *args, **options):
        deleted, _ = TenantSignupVerification.objects.filter(
            otp_expires_at__lte=timezone.now(),
        ).delete()
        self.stdout.write(f'Removed {deleted} expired tenant signup record(s).')
