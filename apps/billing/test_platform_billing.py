import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.tenants.middleware import TenantResolutionMiddleware
from apps.tenants.models import Tenant, TenantMembership

from .models import (
    PlatformInvoice,
    PlatformPayment,
    PlatformPlan,
    TenantSubscription,
)
from .platform_services import create_or_reuse_platform_invoice, process_platform_billing


@override_settings(
    ALLOWED_HOSTS=['*'],
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    PLATFORM_BASE_DOMAIN='logicisp.test',
)
class PlatformBillingTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Platform ISP',
            slug='platform-isp',
            primary_domain='platform-isp.logicisp.test',
            status=Tenant.Status.ACTIVE,
        )
        self.owner = User.objects.create_user(
            username='platform-owner',
            email='owner@platform-isp.test',
            password='test-password',
            is_staff_account=True,
        )
        self.admin_role = Role.objects.get(name=Role.RoleName.ADMIN)
        TenantMembership.objects.create(
            tenant=self.tenant,
            user=self.owner,
            role=self.admin_role,
        )
        self.plan = PlatformPlan.objects.create(
            code='standard-platform',
            name='Standard',
            description='Standard platform plan',
            price=Decimal('1500.00'),
            currency='KES',
            interval_months=1,
        )
        now = timezone.now()
        self.subscription = TenantSubscription.objects.create(
            tenant=self.tenant,
            plan=self.plan,
            status=TenantSubscription.Status.ACTIVE,
            current_period_start=now - timedelta(days=1),
            current_period_end=now + timedelta(days=29),
        )

    def _invoice_and_payment(self):
        now = timezone.now()
        invoice = PlatformInvoice.objects.create(
            tenant=self.tenant,
            subscription=self.subscription,
            plan=self.plan,
            idempotency_key=f'test-invoice-{self.tenant.pk}',
            period_start=now,
            period_end=now + timedelta(days=31),
            amount=self.plan.price,
            currency=self.plan.currency,
            due_at=now,
        )
        payment = PlatformPayment.objects.create(
            invoice=invoice,
            phone_number='254712345678',
            amount=invoice.amount,
            checkout_request_id='ws_CO_PLATFORM_TEST',
        )
        return invoice, payment

    def _success_callback(self, amount='1500'):
        return {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'ws_CO_PLATFORM_TEST',
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': amount},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'PLATFORM123'},
                        ],
                    },
                },
            },
        }

    def test_trial_signup_subscription_is_set_by_owner_creation(self):
        from apps.tenants.views import _create_tenant_owner

        with override_settings(PLATFORM_BASE_DOMAIN='logicisp.test'):
            tenant, _ = _create_tenant_owner(
                'new-owner@example.test',
                'New Owner',
                'New Platform ISP',
                password_hash='hashed-password',
            )

        subscription = TenantSubscription.objects.get(tenant=tenant)
        self.assertEqual(subscription.status, TenantSubscription.Status.TRIAL)
        self.assertEqual(subscription.plan.code, 'trial')
        self.assertEqual(subscription.current_period_end, tenant.trial_ends_at)
        self.assertEqual(
            subscription.current_period_end - subscription.current_period_start,
            timedelta(days=1),
        )

    def test_invoice_is_reused_and_period_starts_after_current_term(self):
        first = create_or_reuse_platform_invoice(self.subscription, self.plan)
        second = create_or_reuse_platform_invoice(self.subscription, self.plan)

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.period_start, self.subscription.current_period_end)
        self.assertGreater(first.period_end, first.period_start)

    def test_inflight_invoice_prevents_a_second_plan_checkout(self):
        invoice = create_or_reuse_platform_invoice(self.subscription, self.plan)
        PlatformPayment.objects.create(
            invoice=invoice,
            phone_number='254712345678',
            amount=invoice.amount,
            status=PlatformPayment.Status.PENDING,
        )
        another_plan = PlatformPlan.objects.create(
            code='alternate-platform',
            name='Alternate',
            price=Decimal('2500.00'),
            currency='KES',
        )

        with self.assertRaisesRegex(ValueError, 'already in progress'):
            create_or_reuse_platform_invoice(self.subscription, another_plan)

    def test_checkout_initiation_never_marks_invoice_or_subscription_paid(self):
        self.client.force_login(self.owner)
        with patch(
            'apps.billing.platform_views.mpesa.stk_push',
            return_value={
                'CheckoutRequestID': 'ws_CO_INITIATED',
                'MerchantRequestID': 'merchant-init',
            },
        ):
            response = self.client.post(
                reverse('core:platform_billing_checkout', args=[self.plan.pk]),
                {'phone_number': '0712345678'},
                HTTP_HOST=self.tenant.primary_domain,
            )

        self.assertRedirects(
            response,
            reverse('core:platform_billing'),
            fetch_redirect_response=False,
        )
        payment = PlatformPayment.objects.get(checkout_request_id='ws_CO_INITIATED')
        self.assertEqual(payment.status, PlatformPayment.Status.PENDING)
        self.assertEqual(payment.invoice.status, PlatformInvoice.Status.PENDING)
        self.assertEqual(self.subscription.status, TenantSubscription.Status.ACTIVE)

    def test_callback_waits_for_stk_query_before_reactivating_tenant(self):
        invoice, payment = self._invoice_and_payment()
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])
        self.subscription.status = TenantSubscription.Status.SUSPENDED
        self.subscription.save(update_fields=['status', 'updated_at'])

        response = self.client.post(
            reverse('billing:platform_mpesa_callback'),
            data=json.dumps(self._success_callback()),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
        )

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PlatformPayment.Status.VERIFYING)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.status, Tenant.Status.SUSPENDED)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, PlatformInvoice.Status.PENDING)

        with patch(
            'apps.billing.platform_services.mpesa.stk_query',
            return_value={
                'ResponseCode': '0',
                'ResultCode': '0',
                'CheckoutRequestID': 'ws_CO_PLATFORM_TEST',
            },
        ) as stk_query:
            process_platform_billing()

        stk_query.assert_called_once_with('ws_CO_PLATFORM_TEST')
        payment.refresh_from_db()
        invoice.refresh_from_db()
        self.subscription.refresh_from_db()
        self.tenant.refresh_from_db()
        self.assertEqual(payment.status, PlatformPayment.Status.PAID)
        self.assertEqual(invoice.status, PlatformInvoice.Status.PAID)
        self.assertEqual(self.subscription.status, TenantSubscription.Status.ACTIVE)
        self.assertEqual(self.tenant.status, Tenant.Status.ACTIVE)

    def test_callback_with_wrong_amount_is_rejected_without_reactivation(self):
        _, payment = self._invoice_and_payment()
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])
        self.subscription.status = TenantSubscription.Status.SUSPENDED
        self.subscription.save(update_fields=['status', 'updated_at'])

        response = self.client.post(
            reverse('billing:platform_mpesa_callback'),
            data=json.dumps(self._success_callback(amount='150')),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
        )

        payment.refresh_from_db()
        self.tenant.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payment.status, PlatformPayment.Status.REJECTED)
        self.assertIn('amount', payment.rejection_reason)
        self.assertEqual(self.tenant.status, Tenant.Status.SUSPENDED)

    def test_trial_expiry_suspends_tenant_and_sends_one_expiry_notice(self):
        trial_plan = PlatformPlan.objects.get(code='trial')
        now = timezone.now()
        self.subscription.plan = trial_plan
        self.subscription.status = TenantSubscription.Status.TRIAL
        self.subscription.current_period_end = now - timedelta(seconds=1)
        self.subscription.save(update_fields=[
            'plan', 'status', 'current_period_end', 'updated_at',
        ])
        self.tenant.status = Tenant.Status.TRIAL
        self.tenant.save(update_fields=['status', 'updated_at'])

        process_platform_billing(now=now)
        process_platform_billing(now=now)

        self.subscription.refresh_from_db()
        self.tenant.refresh_from_db()
        self.assertEqual(self.subscription.status, TenantSubscription.Status.SUSPENDED)
        self.assertEqual(self.tenant.status, Tenant.Status.SUSPENDED)
        self.assertEqual(self.subscription.billing_notices.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_trial_reminder_uses_short_schedule(self):
        trial_plan = PlatformPlan.objects.get(code='trial')
        now = timezone.now()
        self.subscription.plan = trial_plan
        self.subscription.status = TenantSubscription.Status.TRIAL
        self.subscription.current_period_end = now + timedelta(hours=11)
        self.subscription.save(update_fields=[
            'plan', 'status', 'current_period_end', 'updated_at',
        ])

        process_platform_billing(now=now)

        self.assertEqual(
            list(self.subscription.billing_notices.values_list('kind', flat=True)),
            ['trial-12h'],
        )

    def test_suspended_tenant_keeps_read_only_staff_routes_and_blocks_customers(self):
        self.tenant.status = Tenant.Status.SUSPENDED
        self.tenant.save(update_fields=['status', 'updated_at'])
        factory = RequestFactory()

        read_request = factory.get(
            '/admin-portal/payments/',
            HTTP_HOST=self.tenant.primary_domain,
        )
        read_request.user = self.owner
        read_response = TenantResolutionMiddleware(lambda request: None)(read_request)
        self.assertIsNone(read_response)

        write_request = factory.post(
            '/admin-portal/payments/',
            HTTP_HOST=self.tenant.primary_domain,
        )
        write_request.user = self.owner
        write_response = TenantResolutionMiddleware(
            lambda request: None,
        )(write_request)
        self.assertEqual(write_response.status_code, 403)

        task_request = factory.post(
            '/api/internal/run-scheduled-tasks/',
            HTTP_HOST='unresolved.invalid',
        )
        task_request.user = AnonymousUser()
        task_response = TenantResolutionMiddleware(
            lambda request: None,
        )(task_request)
        self.assertIsNone(task_response)
        self.assertFalse(hasattr(task_request, 'tenant'))

        customer_request = factory.get('/', HTTP_HOST=self.tenant.primary_domain)
        customer_request.user = AnonymousUser()
        customer_response = TenantResolutionMiddleware(
            lambda request: None,
        )(customer_request)
        self.assertEqual(customer_response.status_code, 503)

    @override_settings(INTERNAL_TASK_TOKEN='test-internal-token')
    def test_external_scheduler_runs_platform_billing_reconciliation(self):
        from apps.core.views import run_scheduled_tasks

        with patch('apps.core.views.call_command') as call_command:
            unauthorized_request = RequestFactory().post(
                '/api/internal/run-scheduled-tasks/',
            )
            unauthorized_response = run_scheduled_tasks(unauthorized_request)
            self.assertEqual(unauthorized_response.status_code, 401)
            call_command.assert_not_called()

            request = RequestFactory().post(
                '/api/internal/run-scheduled-tasks/',
                HTTP_AUTHORIZATION='Bearer test-internal-token',
            )
            response = run_scheduled_tasks(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [call.args[0] for call in call_command.call_args_list],
            [
                'expire_subscriptions',
                'process_platform_subscriptions',
                'process_customer_payments',
                'sync_mikrotik',
            ],
        )

    def test_expired_term_blocks_customer_before_worker_updates_tenant_status(self):
        self.subscription.current_period_end = timezone.now() - timedelta(seconds=1)
        self.subscription.save(update_fields=['current_period_end', 'updated_at'])
        request = RequestFactory().get('/', HTTP_HOST=self.tenant.primary_domain)
        request.user = AnonymousUser()

        response = TenantResolutionMiddleware(lambda current_request: None)(request)

        self.tenant.refresh_from_db()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.tenant.status, Tenant.Status.ACTIVE)
