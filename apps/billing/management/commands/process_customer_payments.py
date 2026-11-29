from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from apps.billing.models import Payment
from apps.billing.payment_services import process_customer_payment


class Command(BaseCommand):
    help = 'Verify customer M-Pesa callbacks and provision confirmed payments.'

    def handle(self, *args, **options):
        retry_before = timezone.now() - timedelta(seconds=30)
        payment_ids = Payment._base_manager.filter(
            status=Payment.Status.VERIFYING,
            checkout_request_id__isnull=False,
        ).filter(
            Q(last_verification_at__isnull=True)
            | Q(last_verification_at__lte=retry_before),
        ).values_list('pk', flat=True)
        for payment_id in payment_ids.iterator():
            process_customer_payment(payment_id)
