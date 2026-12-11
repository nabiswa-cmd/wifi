from decimal import Decimal
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, StaffProfile, User
from apps.billing.models import (
    BusinessExpense, EarningsPeriod, Payment, Shareholder, ShareholderPayout, WithdrawalRequest,
)
from apps.core.models import SystemSettings
from apps.customers.models import Customer
from apps.packages.models import InternetPackage
from apps.platform.models import FeatureFlag, TenantFeatureOverride
from apps.tenants.models import Tenant, TenantMembership


@override_settings(
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_ADMIN_HOST='admin.logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
)
class ShareholderManagementTests(TestCase):
    def setUp(self):
        tenant = Tenant.objects.get(slug='logic-isp')
        tenant.primary_domain = 'logic-isp.logicisp.test'
        tenant.save(update_fields=['primary_domain'])
        self.client.defaults['HTTP_HOST'] = tenant.primary_domain
        self.admin = self._make_user('share-manager', Role.RoleName.SUPER_ADMIN)
        self.shareholder_user = self._make_user('existing-shareholder', Role.RoleName.SHAREHOLDER)
        SystemSettings.objects.update_or_create(
            pk=1,
            defaults={'subscription_cost': Decimal('1000.00'), 'total_capital': Decimal('0.00')},
        )
        self.flag = FeatureFlag.objects.get(key='SHAREHOLDERS')

    @staticmethod
    def _make_user(username, role_name):
        user = User.objects.create_user(username=username, password='pw12345!', is_staff_account=True)
        role, _ = Role.objects.get_or_create(name=role_name)
        StaffProfile.objects.create(user=user, role=role)
        return user

    def test_main_admin_adds_external_shareholders_and_percentages_use_total_investment(self):
        self.client.force_login(self.admin)
        url = reverse('core:shareholder_management')
        first = self.client.post(url, {
            'action': 'add_shareholder',
            'account_mode': 'new',
            'full_name': 'Amina Investor',
            'username': 'amina-investor',
            'password': 'Saffron-Desk!2026',
            'password_confirmation': 'Saffron-Desk!2026',
            'email': 'amina@example.com',
            'contribution': '250',
            'share_quantity': '10',
        })
        self.assertEqual(first.status_code, 302)
        second = self.client.post(url, {
            'action': 'add_shareholder',
            'account_mode': 'existing',
            'existing_user_id': str(self.shareholder_user.pk),
            'existing_password': 'Copper!River2026',
            'existing_password_confirmation': 'Copper!River2026',
            'full_name': 'Brian Investor',
            'contribution': '750',
        })
        self.assertEqual(second.status_code, 302)

        amina = Shareholder.objects.get(full_name='Amina Investor')
        brian = Shareholder.objects.get(full_name='Brian Investor')
        self.assertEqual(amina.user.username, 'amina-investor')
        self.assertTrue(amina.user.check_password('Saffron-Desk!2026'))
        self.assertEqual(brian.user_id, self.shareholder_user.pk)
        self.shareholder_user.refresh_from_db()
        self.assertTrue(self.shareholder_user.check_password('Copper!River2026'))
        self.assertTrue(TenantMembership.objects.filter(
            tenant_id=amina.tenant_id, user=amina.user,
            role__name=Role.RoleName.SHAREHOLDER, is_active=True,
        ).exists())
        self.flag.refresh_from_db()
        TenantFeatureOverride.objects.update_or_create(
            tenant_id=amina.tenant_id, flag=self.flag, defaults={'enabled': True},
        )
        shareholder_client = self.client_class()
        shareholder_client.defaults['HTTP_HOST'] = 'logic-isp.logicisp.test'
        self.assertTrue(shareholder_client.login(
            username='amina-investor', password='Saffron-Desk!2026',
        ))
        self.assertEqual(
            shareholder_client.get(reverse('core:revenue_dashboard')).status_code, 200,
        )
        self.assertEqual(amina.percentage, Decimal('25.00'))
        self.assertEqual(brian.percentage, Decimal('75.00'))
        self.assertEqual(SystemSettings.objects.get(pk=1).total_capital, Decimal('1000.00'))

    def test_expenses_are_deducted_and_admin_can_record_proxy_payouts(self):
        shareholder = Shareholder.objects.create(
            user=None, full_name='External Investor', contribution=Decimal('1000.00'),
            payment_phone='0712000000',
        )
        period = EarningsPeriod.objects.create(
            label='Current earnings', start_at=timezone.now() - timedelta(days=20),
        )
        package = InternetPackage.objects.create(
            name='Day', price=100, duration=1, duration_unit='DAYS',
        )
        customer = Customer.objects.create(full_name='Customer', phone_number='254712345678')
        Payment.objects.create(
            customer=customer, package=package, phone_number='254712345678',
            amount=5000, status=Payment.Status.SUCCESS,
        )
        self.client.force_login(self.admin)

        expense_response = self.client.post(reverse('core:shareholder_management'), {
            'action': 'record_expense', 'description': 'Router maintenance', 'amount': '200',
        })
        self.assertEqual(expense_response.status_code, 302)
        self.assertEqual(BusinessExpense.objects.get().amount, Decimal('200.00'))
        projection = self.client.get(reverse('core:shareholder_management'))
        self.assertEqual(projection.context['distributable_profit'], Decimal('3800.00'))
        self.client.post(reverse('core:shareholder_management'), {
            'action': 'record_payout_request',
            'shareholder_id': shareholder.pk,
            'payout_amount': '1000',
        })
        self.assertFalse(WithdrawalRequest.objects.exists())
        self.client.post(reverse('core:subscribe_new_period'))
        period.refresh_from_db()
        self.assertEqual(period.distributable_profit, Decimal('3800.00'))

        payout_response = self.client.post(reverse('core:shareholder_management'), {
            'action': 'record_payout_request',
            'shareholder_id': shareholder.pk,
            'payout_amount': '1000',
        })
        self.assertEqual(payout_response.status_code, 302)
        payout_request = WithdrawalRequest.objects.get()
        self.assertEqual(payout_request.requested_by, self.admin)
        self.assertEqual(payout_request.payment_phone, '0712000000')

        response = self.client.get(reverse('core:shareholder_management'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Router maintenance')
        self.assertContains(response, 'External Investor')

    def test_feature_toggle_hides_shareholder_pages_but_keeps_admin_records(self):
        Shareholder.objects.create(
            user=None, full_name='Retained Investor', contribution=Decimal('500.00'),
        )
        self.client.force_login(self.admin)
        manage_url = reverse('core:shareholder_management')
        self.client.post(manage_url, {'action': 'toggle_feature', 'enabled': 'true'})
        override = TenantFeatureOverride.objects.get(flag=self.flag)
        self.assertTrue(override.enabled)

        shareholder_client = self.client_class()
        shareholder_client.defaults['HTTP_HOST'] = 'logic-isp.logicisp.test'
        shareholder_client.force_login(self.shareholder_user)
        self.client.post(manage_url, {'action': 'toggle_feature', 'enabled': 'false'})
        override.refresh_from_db()
        self.assertFalse(override.enabled)

        self.assertEqual(shareholder_client.get(reverse('core:revenue_dashboard')).status_code, 404)
        self.assertEqual(shareholder_client.get(reverse('core:my_transactions')).status_code, 404)
        self.assertEqual(self.client.get(reverse('core:revenue_dashboard')).status_code, 200)
        admin_records = self.client.get(manage_url)
        self.assertEqual(admin_records.status_code, 200)
        self.assertContains(admin_records, 'Retained Investor')
        self.assertEqual(shareholder_client.get(reverse('core:shareholder_management')).status_code, 403)

    def test_cycle_close_freezes_expenses_and_distributes_net_profit_by_investment(self):
        first = Shareholder.objects.create(
            user=None, full_name='Amina', contribution=Decimal('250.00'),
        )
        second = Shareholder.objects.create(
            user=None, full_name='Brian', contribution=Decimal('750.00'),
        )
        period = EarningsPeriod.objects.create(
            label='Investment cycle', start_at=timezone.now() - timedelta(days=20),
        )
        package = InternetPackage.objects.create(
            name='Day', price=100, duration=1, duration_unit='DAYS',
        )
        customer = Customer.objects.create(full_name='Customer', phone_number='254712345678')
        Payment.objects.create(
            customer=customer, package=package, phone_number='254712345678',
            amount=5000, status=Payment.Status.SUCCESS,
        )
        self.client.force_login(self.admin)
        self.client.post(reverse('core:shareholder_management'), {
            'action': 'record_expense', 'description': 'Repairs', 'amount': '200',
        })

        response = self.client.post(reverse('core:subscribe_new_period'))
        self.assertEqual(response.status_code, 302)
        period.refresh_from_db()
        self.assertEqual(period.operating_expenses, Decimal('200.00'))
        self.assertEqual(period.distributable_profit, Decimal('3800.00'))
        payouts = {
            payout.shareholder_id: payout
            for payout in ShareholderPayout.objects.filter(period=period)
        }
        self.assertEqual(payouts[first.pk].earnings, Decimal('950.00'))
        self.assertEqual(payouts[second.pk].earnings, Decimal('2850.00'))
        from apps.core.finance import wallet_summary
        self.assertEqual(wallet_summary()['expenses'], Decimal('200.00'))
        self.assertEqual(wallet_summary()['balance'], Decimal('3800.00'))
