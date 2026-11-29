from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.customers.models import Customer
from apps.packages.models import InternetPackage
from apps.platform.test_utils import login_as_platform_owner
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant, TenantPayoutProfile

from .forms import TenantSettlementAdminForm
from .models import Payment, TenantSettlement
from .settlements import tenant_settlement_summary


class TenantSettlementTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Settlement ISP',
            slug='settlement-isp',
            primary_domain='testserver',
            platform_commission_percent=Decimal('5.00'),
        )
        with tenant_context(self.tenant):
            self.package = InternetPackage.objects.create(
                name='Daily access',
                price=100,
                duration=1,
            )
            self.customer = Customer.objects.create(
                full_name='Settlement Customer',
                phone_number='254712345678',
            )

    def _payment(self, amount='100.00', status=Payment.Status.PENDING):
        with tenant_context(self.tenant):
            payment = Payment.objects.create(
                tenant=self.tenant,
                customer=self.customer,
                package=self.package,
                phone_number=self.customer.phone_number,
                amount=Decimal(amount),
                status=status,
            )
        return payment

    def test_successful_payment_snapshots_five_percent_commission(self):
        payment = self._payment()
        payment.mark_success(
            receipt='SETTLE001',
            transaction_time=timezone.now(),
            raw_payload={},
        )
        payment.refresh_from_db()

        self.assertEqual(payment.platform_commission_percent, Decimal('5.00'))
        self.assertEqual(payment.platform_commission_amount, Decimal('5.00'))
        self.assertEqual(payment.tenant_net_amount, Decimal('95.00'))

    def test_success_uses_the_commission_rate_at_payment_time(self):
        self.tenant.platform_commission_percent = Decimal('12.50')
        self.tenant.save(update_fields=['platform_commission_percent'])
        payment = self._payment(amount='11.99')

        payment.mark_success('SETTLE002', timezone.now(), {})

        self.assertEqual(payment.platform_commission_amount, Decimal('1.50'))
        self.assertEqual(payment.tenant_net_amount, Decimal('10.49'))

    def test_summary_is_scoped_to_tenant_and_manual_settlements(self):
        payment = self._payment()
        payment.mark_success('SETTLE003', timezone.now(), {})
        TenantPayoutProfile.objects.create(
            tenant=self.tenant,
            recipient_name='Settlement ISP Ltd',
            destination='254712345678',
        )
        TenantSettlement.objects.create(
            tenant=self.tenant,
            amount_paid=Decimal('40.00'),
            gross_collected=Decimal('100.00'),
            platform_commission=Decimal('5.00'),
            tenant_amount_due=Decimal('95.00'),
            method=TenantSettlement.Method.MPESA,
            recipient_name='Settlement ISP Ltd',
            destination='254712345678',
            transaction_reference='TRANSFER001',
        )

        summary = tenant_settlement_summary(self.tenant)

        self.assertEqual(summary['gross_collected'], Decimal('100.00'))
        self.assertEqual(summary['platform_commission'], Decimal('5.00'))
        self.assertEqual(summary['tenant_net'], Decimal('95.00'))
        self.assertEqual(summary['settled'], Decimal('40.00'))
        self.assertEqual(summary['outstanding'], Decimal('55.00'))

    def test_manual_settlement_form_rejects_amount_above_tenant_balance(self):
        payment = self._payment()
        payment.mark_success('SETTLE004', timezone.now(), {})
        TenantPayoutProfile.objects.create(
            tenant=self.tenant,
            recipient_name='Settlement ISP Ltd',
            destination='254712345678',
        )
        form = TenantSettlementAdminForm(data={
            'tenant': str(self.tenant.pk),
            'amount_paid': '95.01',
            'transaction_reference': 'TRANSFER002',
            'note': '',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('amount_paid', form.errors)

    def test_refunded_payment_is_not_available_for_settlement(self):
        payment = self._payment(status=Payment.Status.REFUNDED)
        payment.platform_commission_percent = Decimal('5.00')
        payment.platform_commission_amount = Decimal('5.00')
        payment.tenant_net_amount = Decimal('95.00')
        payment.save(update_fields=[
            'platform_commission_percent',
            'platform_commission_amount',
            'tenant_net_amount',
        ])

        summary = tenant_settlement_summary(self.tenant)

        self.assertEqual(summary['gross_collected'], Decimal('0.00'))
        self.assertEqual(summary['outstanding'], Decimal('0.00'))

    @override_settings(ROOT_URLCONF='config.platform_urls', PLATFORM_ADMIN_HOST='testserver')
    def test_platform_admin_records_manual_settlement_and_destination_snapshot(self):
        payment = self._payment()
        payment.mark_success('SETTLE005', timezone.now(), {})
        TenantPayoutProfile.objects.create(
            tenant=self.tenant,
            recipient_name='Settlement ISP Ltd',
            destination='254712345678',
        )
        platform_admin = User.objects.create_superuser(
            username='settlement-platform-admin',
            password='test-password',
            email='settlement-admin@example.test',
        )
        login_as_platform_owner(self.client, platform_admin)

        response = self.client.post(
            reverse('admin:billing_tenantsettlement_add'),
            {
                'tenant': str(self.tenant.pk),
                'amount_paid': '50.00',
                'transaction_reference': 'TRANSFER005',
                'note': 'First manual transfer',
                '_save': 'Save',
            },
            HTTP_HOST='testserver',
        )

        self.assertEqual(response.status_code, 302)
        settlement = TenantSettlement.objects.get(transaction_reference='TRANSFER005')
        self.assertEqual(settlement.amount_paid, Decimal('50.00'))
        self.assertEqual(settlement.gross_collected, Decimal('100.00'))
        self.assertEqual(settlement.platform_commission, Decimal('5.00'))
        self.assertEqual(settlement.tenant_amount_due, Decimal('95.00'))
        self.assertEqual(settlement.destination, '254712345678')
        self.assertEqual(settlement.settled_by, platform_admin)
