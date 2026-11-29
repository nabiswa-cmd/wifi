from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.customers.models import Customer
from apps.platform.models import PlatformAuditEvent
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant
from apps.packages.models import InternetPackage

from .models import Payment, PaymentRefund
from .refunds import record_verified_manual_refund
from .settlements import tenant_settlement_summary


class ManualRefundTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Refund ISP', slug='refund-isp')
        self.owner = User.objects.create_user(
            username='refund-platform-owner',
            email='refund-owner@example.test',
            password='test-password',
            is_staff=True,
            is_superuser=True,
        )
        with tenant_context(self.tenant):
            self.package = InternetPackage.objects.create(name='Day pass', price=100, duration=1)
            self.customer = Customer.objects.create(
                full_name='Refund customer',
                phone_number='254712345678',
            )
            self.payment = Payment.objects.create(
                tenant=self.tenant,
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=Decimal('100.00'),
                status=Payment.Status.SUCCESS,
                platform_commission_percent=Decimal('5.00'),
                platform_commission_amount=Decimal('5.00'),
                tenant_net_amount=Decimal('95.00'),
            )

    def test_verified_refund_is_audited_without_changing_payment_or_access(self):
        refund = record_verified_manual_refund(
            payment_id=self.payment.pk,
            amount='35.00',
            reversal_reference='REVERSAL-001',
            reason='Customer service adjustment',
            verified_by=self.owner,
        )

        self.payment.refresh_from_db()
        self.assertEqual(refund.payment_id, self.payment.pk)
        self.assertEqual(refund.amount, Decimal('35.00'))
        self.assertEqual(refund.tenant_amount_reversed, Decimal('33.25'))
        self.assertEqual(refund.platform_commission_reversed, Decimal('1.75'))
        self.assertEqual(self.payment.status, Payment.Status.SUCCESS)
        self.assertFalse(hasattr(self.payment, 'subscription'))
        summary = tenant_settlement_summary(self.tenant)
        self.assertEqual(summary['gross_refunds'], Decimal('35.00'))
        self.assertEqual(summary['outstanding'], Decimal('61.75'))
        self.assertTrue(
            PlatformAuditEvent.objects.filter(
                action='billing.manual_refund_verified',
                target_tenant=self.tenant,
                target_id=str(refund.pk),
            ).exists()
        )

    def test_refund_total_cannot_exceed_successful_payment(self):
        record_verified_manual_refund(
            payment_id=self.payment.pk,
            amount='65.00',
            reversal_reference='REVERSAL-002',
            reason='First partial refund',
            verified_by=self.owner,
        )

        with self.assertRaisesMessage(ValidationError, 'cannot exceed the payment amount'):
            record_verified_manual_refund(
                payment_id=self.payment.pk,
                amount='35.01',
                reversal_reference='REVERSAL-003',
                reason='Second partial refund',
                verified_by=self.owner,
            )

    def test_only_successful_payments_can_be_refunded(self):
        self.payment.status = Payment.Status.FAILED
        self.payment.save(update_fields=['status', 'updated_at'])

        with self.assertRaisesMessage(ValidationError, 'Only a successful'):
            record_verified_manual_refund(
                payment_id=self.payment.pk,
                amount='10.00',
                reversal_reference='REVERSAL-004',
                reason='Not paid',
                verified_by=self.owner,
            )

    def test_refund_records_the_verification_time(self):
        before = timezone.now()
        refund = record_verified_manual_refund(
            payment_id=self.payment.pk,
            amount='1.00',
            reversal_reference='REVERSAL-005',
            reason='Verified refund',
            verified_by=self.owner,
        )
        self.assertGreaterEqual(refund.verified_at, before)

    def test_refund_allocation_must_match_gross_amount(self):
        refund = PaymentRefund(
            payment=self.payment,
            amount=Decimal('10.00'),
            reversal_reference='REVERSAL-006',
            reason='Allocation validation',
            verified_by=self.owner,
            tenant_amount_reversed=Decimal('9.00'),
            platform_commission_reversed=Decimal('0.50'),
        )

        with self.assertRaisesMessage(ValidationError, 'must add up to the gross refund'):
            refund.full_clean()

