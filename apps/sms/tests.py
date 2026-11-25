import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, StaffProfile, User
from apps.billing.models import PlatformPlan, Subscription, TenantSubscription
from apps.customers.models import Customer
from apps.packages.models import InternetPackage
from apps.tenants.models import Tenant, TenantMembership

from . import providers, services
from .models import SmsFeaturePayment, SmsFeaturePricing, SmsMessage, SmsRecipient
from .payments import record_activation_callback, verify_activation_payment

AT = dict(
    SMS_PROVIDER='africastalking', AT_USERNAME='sandbox', AT_API_KEY='test-key',
    AT_SENDER_ID='', AT_ENV='sandbox',
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    PLATFORM_BASE_DOMAIN='logicisp.test', PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    SECURE_SSL_REDIRECT=False,
    MPESA_CONSUMER_KEY='test-consumer-key', MPESA_CONSUMER_SECRET='test-consumer-secret',
    MPESA_SHORTCODE='174379', MPESA_PARTY_B='174379', MPESA_PASSKEY='test-passkey',
)


def at_response(*rows):
    response = MagicMock(status_code=201)
    response.json.return_value = {'SMSMessageData': {'Recipients': [
        {'statusCode': code, 'number': number, 'status': status, 'cost': 'KES 0.8000', 'messageId': f'ATid_{i}'}
        for i, (number, code, status) in enumerate(rows)
    ]}}
    return response


@override_settings(**AT)
class SmsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Alpha ISP', slug='alpha', primary_domain='alpha.logicisp.test')
        self.other = Tenant.objects.create(name='Beta ISP', slug='beta', primary_domain='beta.logicisp.test')
        self.admin = self._staff('alpha-admin', self.tenant, Role.RoleName.ADMIN)
        self.operator = self._staff('alpha-op', self.tenant, Role.RoleName.OPERATOR)
        self.beta_admin = self._staff('beta-admin', self.other, Role.RoleName.ADMIN)
        now = timezone.now()
        for tenant in (self.tenant, self.other):
            TenantSubscription.objects.create(
                tenant=tenant, plan=PlatformPlan.objects.get(code='trial'),
                status=TenantSubscription.Status.TRIAL,
                current_period_start=now, current_period_end=now + timedelta(days=1),
            )
        SmsFeaturePricing.objects.create(pk=1, daily_price=Decimal('50.00'))
        self.activation = SmsFeaturePayment.objects.create(
            tenant=self.tenant,
            phone_number='254712345678',
            amount=Decimal('50.00'),
            status=SmsFeaturePayment.Status.PAID,
            verified_at=now,
            activated_until=now + timedelta(hours=24),
        )
        package = InternetPackage.objects.create(tenant=self.tenant, name='Hour', price=10, duration=1,
                                                 duration_unit=InternetPackage.DurationUnit.HOURS)
        self.active = self._customer(self.tenant, '0712000001')
        self.expiring = self._customer(self.tenant, '0712000002')
        self.expired = self._customer(self.tenant, '0712000003')
        self.never_paid = self._customer(self.tenant, '0712000004')
        self.blocked = self._customer(self.tenant, '0712000005', status=Customer.Status.BLOCKED)
        self.beta_customer = self._customer(self.other, '0712000009')
        for customer, delta in ((self.active, timedelta(days=3)), (self.expiring, timedelta(hours=5)),
                                (self.expired, -timedelta(days=2))):
            Subscription.objects.create(
                tenant=self.tenant, customer=customer, package=package,
                status=Subscription.Status.ACTIVE if delta > timedelta(0) else Subscription.Status.EXPIRED,
                expiry_time=now + delta,
            )

    def _staff(self, username, tenant, role_name):
        user = User.objects.create_user(username=username, password='pw', is_staff_account=True)
        role = Role.objects.get(name=role_name)
        StaffProfile.objects.create(user=user, role=role)
        TenantMembership.objects.create(tenant=tenant, user=user, role=role)
        return user

    def _customer(self, tenant, phone, status=Customer.Status.ACTIVE):
        return Customer._base_manager.create(
            tenant=tenant, full_name=f'C {phone}', phone_number=phone.replace('0', '254', 1), status=status,
        )

    # audiences ---------------------------------------------------------
    def test_audiences_only_include_this_tenants_customers(self):
        A = SmsMessage.Audience
        all_numbers = services.audience_numbers(self.tenant, A.ALL)
        self.assertNotIn('254712000009', all_numbers)
        self.assertNotIn('254712000005', all_numbers)  # blocked customers are excluded
        self.assertEqual(len(all_numbers), 4)
        self.assertEqual(services.audience_numbers(self.tenant, A.ACTIVE), ['254712000001', '254712000002'])
        self.assertEqual(services.audience_numbers(self.tenant, A.EXPIRING), ['254712000002'])
        self.assertEqual(services.audience_numbers(self.tenant, A.EXPIRED), ['254712000003'])

    def test_custom_numbers_are_normalised_deduplicated_and_validated(self):
        numbers = services.audience_numbers(
            self.tenant, SmsMessage.Audience.CUSTOM, '0712345678, +254712345678\n0722000000')
        self.assertEqual(numbers, ['254712345678', '254722000000'])
        with self.assertRaises(services.SmsError):
            services.audience_numbers(self.tenant, SmsMessage.Audience.CUSTOM, '12345')

    # queueing ----------------------------------------------------------
    def test_queue_adds_business_name_prefix_and_one_recipient_row_each(self):
        message, created = services.queue_message(
            self.tenant, self.admin, SmsMessage.Audience.ACTIVE, 'Maintenance tonight.')
        self.assertTrue(created)
        self.assertEqual(message.full_text, 'Alpha ISP: Maintenance tonight.')
        self.assertEqual(message.recipients.count(), 2)
        self.assertEqual(message.tenant_id, self.tenant.pk)

    def test_same_idempotency_key_never_queues_twice(self):
        import uuid
        key = uuid.uuid4()
        first, c1 = services.queue_message(self.tenant, self.admin, 'ALL', 'Hello', idempotency_key=key)
        second, c2 = services.queue_message(self.tenant, self.admin, 'ALL', 'Hello', idempotency_key=key)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual((c1, c2), (True, False))
        self.assertEqual(SmsMessage.objects.filter(tenant=self.tenant).count(), 1)

    def test_validation_errors(self):
        with self.assertRaises(services.SmsError):
            services.queue_message(self.tenant, self.admin, 'ALL', '   ')
        with self.assertRaises(services.SmsError):
            services.queue_message(self.tenant, self.admin, 'ALL', 'x' * 500)
        with override_settings(SMS_DAILY_LIMIT_PER_TENANT=3):
            with self.assertRaises(services.SmsError):
                services.queue_message(self.tenant, self.admin, 'ALL', 'Hi')  # 4 recipients > 3
        with override_settings(AT_API_KEY=''):
            with self.assertRaises(services.SmsError):
                services.queue_message(self.tenant, self.admin, 'ALL', 'Hi')

    def test_sending_requires_current_24_hour_activation(self):
        self.activation.activated_until = timezone.now() - timedelta(seconds=1)
        self.activation.save(update_fields=['activated_until'])

        with self.assertRaisesMessage(services.SmsError, 'Activate SMS for 24 hours'):
            services.queue_message(self.tenant, self.admin, 'ALL', 'Hi')

    def test_successful_stk_callback_is_verified_before_activation(self):
        self.activation.delete()
        payment = SmsFeaturePayment.objects.create(
            tenant=self.tenant,
            phone_number='254712345678',
            amount=Decimal('50.00'),
            checkout_request_id='sms-checkout-1',
        )
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': payment.checkout_request_id,
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 50},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'SMSRCPT0001'},
                        ],
                    },
                },
            },
        }
        self.assertIsNone(record_activation_callback(callback))
        payment.refresh_from_db()
        self.assertEqual(payment.status, SmsFeaturePayment.Status.VERIFYING)

        now = timezone.now()
        with patch(
            'apps.sms.payments.mpesa.stk_query',
            return_value={
                'ResponseCode': '0',
                'ResultCode': '0',
                'CheckoutRequestID': payment.checkout_request_id,
            },
        ):
            self.assertTrue(verify_activation_payment(payment.pk, now=now))
        payment.refresh_from_db()
        self.assertEqual(payment.status, SmsFeaturePayment.Status.PAID)
        self.assertEqual(payment.activated_until, now + timedelta(hours=24))

    def test_activation_view_sends_tenant_initiated_stk_prompt(self):
        self.activation.delete()
        client = self._client(self.admin, self.tenant)
        with patch(
            'apps.sms.views.mpesa.stk_push',
            return_value={'CheckoutRequestID': 'sms-checkout-2', 'MerchantRequestID': 'merchant-2'},
        ) as stk_push:
            response = client.post(reverse('sms:activate'), {'phone_number': '0712345678'})

        self.assertEqual(response.status_code, 302)
        payment = SmsFeaturePayment.objects.get(tenant=self.tenant)
        self.assertEqual(payment.status, SmsFeaturePayment.Status.PENDING)
        self.assertEqual(payment.phone_number, '254712345678')
        self.assertEqual(stk_push.call_args.kwargs['callback_url'], 'https://logicisp.test/billing/sms/callback/')

    def test_inactive_platform_subscription_blocks_sending(self):
        Tenant.objects.filter(pk=self.tenant.pk).update(status=Tenant.Status.SUSPENDED)
        self.tenant.refresh_from_db()
        with self.assertRaises(services.SmsError):
            services.queue_message(self.tenant, self.admin, 'ALL', 'Hi')

    # delivery ----------------------------------------------------------
    @patch('apps.sms.providers.requests.post')
    def test_worker_sends_in_one_request_and_records_provider_results(self, post):
        message, _ = services.queue_message(self.tenant, self.admin, 'ACTIVE', 'Hello')
        post.return_value = at_response(('+254712000001', 101, 'Success'), ('+254712000002', 403, 'InvalidPhoneNumber'))

        sent = services.process_queue()

        self.assertEqual(sent, 1)
        self.assertEqual(post.call_count, 1)
        _, kwargs = post.call_args
        self.assertEqual(kwargs['headers']['apiKey'], 'test-key')
        self.assertEqual(kwargs['data']['to'], '+254712000001,+254712000002')
        self.assertTrue(post.call_args[0][0].startswith('https://api.sandbox.africastalking.com'))
        message.refresh_from_db()
        self.assertEqual(message.status, SmsMessage.Status.PARTIAL)
        ok = SmsRecipient.objects.get(message=message, phone_number='254712000001')
        bad = SmsRecipient.objects.get(message=message, phone_number='254712000002')
        self.assertEqual((ok.status, ok.provider_message_id), (SmsRecipient.Status.SENT, 'ATid_0'))
        self.assertEqual((bad.status, bad.error), (SmsRecipient.Status.FAILED, 'InvalidPhoneNumber'))

    @patch('apps.sms.providers.requests.post')
    def test_provider_outage_retries_then_fails_and_never_double_sends(self, post):
        message, _ = services.queue_message(self.tenant, self.admin, 'ACTIVE', 'Hello')
        post.side_effect = providers.requests.ConnectionError('down')
        start = timezone.now()
        for n in range(5):
            services.process_queue(now=start + timedelta(minutes=5 * n))
        self.assertEqual(post.call_count, services.MAX_ATTEMPTS)
        message.refresh_from_db()
        self.assertEqual(message.status, SmsMessage.Status.FAILED)

    @patch('apps.sms.providers.requests.post')
    def test_already_sent_recipients_are_not_resent(self, post):
        services.queue_message(self.tenant, self.admin, 'ACTIVE', 'Hello')
        post.return_value = at_response(('+254712000001', 101, 'Success'), ('+254712000002', 101, 'Success'))
        services.process_queue()
        services.process_queue(now=timezone.now() + timedelta(minutes=10))
        self.assertEqual(post.call_count, 1)

    @patch('apps.sms.providers.requests.post')
    def test_suspended_tenant_messages_are_not_sent(self, post):
        message, _ = services.queue_message(self.tenant, self.admin, 'ACTIVE', 'Hello')
        Tenant.objects.filter(pk=self.tenant.pk).update(status=Tenant.Status.SUSPENDED)
        services.process_queue()
        post.assert_not_called()
        message.refresh_from_db()
        self.assertEqual(message.status, SmsMessage.Status.FAILED)

    # web ---------------------------------------------------------------
    def _client(self, user, tenant):
        client = Client()
        client.force_login(user)
        client.defaults['HTTP_HOST'] = tenant.primary_domain
        return client

    def test_only_admins_can_use_sms_pages(self):
        self.assertEqual(self._client(self.operator, self.tenant).get(reverse('sms:home')).status_code, 403)
        self.assertEqual(self._client(self.admin, self.tenant).get(reverse('sms:home')).status_code, 200)

    def test_posting_the_form_queues_a_message_and_double_submit_is_ignored(self):
        import uuid
        client = self._client(self.admin, self.tenant)
        data = {'audience': 'ACTIVE', 'body': 'Promo today', 'custom_numbers': '', 'idempotency_key': str(uuid.uuid4())}
        r1 = client.post(reverse('sms:home'), data)
        r2 = client.post(reverse('sms:home'), data)
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(r1['Location'], r2['Location'])
        self.assertEqual(SmsMessage.objects.filter(tenant=self.tenant).count(), 1)

    def test_a_tenant_cannot_open_another_tenants_message(self):
        message, _ = services.queue_message(self.tenant, self.admin, 'ACTIVE', 'Private')
        response = self._client(self.beta_admin, self.other).get(reverse('sms:detail', args=[message.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self._client(self.admin, self.tenant).get(reverse('sms:detail', args=[message.pk])).status_code, 200)

    def test_page_says_sms_is_not_set_up_when_unconfigured(self):
        with override_settings(AT_API_KEY=''):
            response = self._client(self.admin, self.tenant).get(reverse('sms:home'))
        self.assertContains(response, 'not set up')
