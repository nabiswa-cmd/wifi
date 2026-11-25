from django.core.management.base import BaseCommand

from apps.sms.payments import reconcile_activation_payments
from apps.sms.services import process_queue


class Command(BaseCommand):
    help = 'Send queued tenant SMS messages through the configured provider.'

    def handle(self, *args, **options):
        verified = reconcile_activation_payments()
        sent = process_queue()
        self.stdout.write(
            self.style.SUCCESS(
                f'Verified {verified} SMS activation payment(s); sent {sent} message recipient(s).'
            )
        )
