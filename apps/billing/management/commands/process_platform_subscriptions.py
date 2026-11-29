from django.core.management.base import BaseCommand

from apps.billing.platform_services import process_platform_billing


class Command(BaseCommand):
    help = 'Verify platform subscription payments and process billing lifecycle notices.'

    def handle(self, *args, **options):
        verified = process_platform_billing()
        self.stdout.write(
            self.style.SUCCESS(
                f'Platform subscription lifecycle processed; {verified} payment(s) verified.'
            )
        )
