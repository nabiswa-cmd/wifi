import json
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.billing.models import Payment, PaymentCallbackAudit
from apps.customers.models import Customer
from apps.mikrotik.models import MikroTikProfile, MikroTikRouter
from apps.packages.models import InternetPackage
from apps.tenants.context import tenant_context
from apps.tenants.models import Tenant


@override_settings(
    PLATFORM_BASE_DOMAIN='logicisp.test',
    PLATFORM_DEFAULT_TENANT_SLUG='logic-isp',
    ALLOWED_HOSTS=['logicisp.test', '.logicisp.test', 'testserver'],
    SECURE_SSL_REDIRECT=False,
    MPESA_CALLBACK_URL='https://logicisp.test/api/mpesa/callback/',
)
class TenantCollectionCallbackTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Collection ISP',
            slug='collection-isp',
            primary_domain='collection-isp.logicisp.test',
        )
        with tenant_context(self.tenant):
            # A package can only be sold when it is mapped to one of this business's
            # active routers; otherwise a customer could pay and never get connected.
            router = MikroTikRouter.objects.create(
                name='Collection router', host='', username='', password='',
            )
            profile = MikroTikProfile.objects.create(
                router=router, service_type=MikroTikProfile.ServiceType.HOTSPOT,
                profile_name='Daily access', rate_limit='2M/5M',
            )
            self.package = InternetPackage.objects.create(
                name='Daily access',
                price=100,
                duration=1,
                mikrotik_profile=profile,
            )

    @patch(
        'apps.billing.payment_services.mpesa.stk_query',
        return_value={
            'ResponseCode': '0',
            'ResultCode': '1032',
            'CheckoutRequestID': 'tenant-checkout-1',
        },
    )
    @patch(
        'apps.billing.views.mpesa.stk_push',
        return_value={
            'CheckoutRequestID': 'tenant-checkout-1',
            'MerchantRequestID': 'tenant-merchant-1',
        },
    )
    def test_shared_daraja_account_uses_tenant_callback_host(self, stk_push, stk_query):
        response = self.client.post(
            reverse('billing:initiate_purchase', args=[self.package.pk]),
            {'phone_number': '0712345678', 'mac': 'AA:BB:CC:DD:EE:FF'},
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            stk_push.call_args.kwargs['callback_url'],
            'https://collection-isp.logicisp.test/api/mpesa/callback/',
        )

        payment = Payment.objects.get(checkout_request_id='tenant-checkout-1')
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'tenant-checkout-1',
                    'ResultCode': 1032,
                    'ResultDesc': 'Request cancelled by user',
                },
            },
        }
        callback_response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(callback_response.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.VERIFYING)
        self.assertIsNone(payment.raw_callback_payload)
        with self.captureOnCommitCallbacks(execute=True):
            call_command('process_customer_payments')
        stk_query.assert_called_once_with('tenant-checkout-1')
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CANCELLED)

    @patch('apps.billing.payment_services.mpesa.stk_query')
    @patch(
        'apps.billing.views.mpesa.stk_push',
        return_value={
            'CheckoutRequestID': 'tenant-checkout-amount-mismatch',
            'MerchantRequestID': 'tenant-merchant-amount-mismatch',
        },
    )
    def test_success_callback_rejects_wrong_amount_before_verification(self, stk_push, stk_query):
        self.client.post(
            reverse('billing:initiate_purchase', args=[self.package.pk]),
            {'phone_number': '0712345678', 'mac': 'AA:BB:CC:DD:EE:FF'},
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        payment = Payment.objects.get(checkout_request_id='tenant-checkout-amount-mismatch')
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': payment.checkout_request_id,
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 99},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'WRONGAMOUNT'},
                        ],
                    },
                },
            },
        }

        response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertIsNone(payment.raw_callback_payload)
        audit = PaymentCallbackAudit.objects.get(payment=payment)
        self.assertEqual(audit.outcome, PaymentCallbackAudit.Outcome.PAYMENT_MISMATCH)
        self.assertEqual(len(audit.checkout_request_hash), 64)
        self.assertEqual(len(audit.payload_sha256), 64)
        stk_query.assert_not_called()

    @patch('apps.billing.payment_services.provision_customer_payment')
    @patch('apps.billing.views.connect_payment_device', return_value=None)
    @patch(
        'apps.billing.payment_services.mpesa.stk_query',
        return_value={
            'ResponseCode': '0',
            'ResultCode': '0',
            'CheckoutRequestID': 'tenant-checkout-reconnect',
        },
    )
    @patch(
        'apps.billing.views.mpesa.stk_push',
        return_value={
            'CheckoutRequestID': 'tenant-checkout-reconnect',
            'MerchantRequestID': 'tenant-merchant-reconnect',
        },
    )
    def test_reconnect_retries_verification_for_a_stored_callback_receipt(
        self, stk_push, stk_query, connect_device, provision_payment,
    ):
        self.client.post(
            reverse('billing:initiate_purchase', args=[self.package.pk]),
            {'phone_number': '0712345678', 'mac': 'AA:BB:CC:DD:EE:FF'},
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        payment = Payment.objects.get(checkout_request_id='tenant-checkout-reconnect')
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': payment.checkout_request_id,
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 100},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'RECN123456'},
                        ],
                    },
                },
            },
        }
        self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse('billing:reconnect'),
                {'code': 'RECN123456', 'mac': 'AA:BB:CC:DD:EE:FF'},
                HTTP_HOST=self.tenant.primary_domain,
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        stk_query.assert_called_once_with(payment.checkout_request_id)
        connect_device.assert_called_once()
        provision_payment.assert_called_once_with(payment.pk)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertTrue(payment.subscription.is_currently_entitled())

    @patch('apps.billing.payment_services.mpesa.stk_query')
    @patch(
        'apps.billing.views.mpesa.stk_push',
        return_value={
            'CheckoutRequestID': 'tenant-checkout-reused-receipt',
            'MerchantRequestID': 'tenant-merchant-reused-receipt',
        },
    )
    def test_success_callback_rejects_a_receipt_already_used_by_another_payment(
        self, stk_push, stk_query,
    ):
        with tenant_context(self.tenant):
            existing_customer = Customer.objects.create(
                full_name='Existing customer',
                phone_number='254712345670',
            )
            Payment.objects.create(
                customer=existing_customer,
                package=self.package,
                phone_number=existing_customer.phone_number,
                amount=self.package.price,
                status=Payment.Status.SUCCESS,
                mpesa_receipt_number='USED123',
            )
        self.client.post(
            reverse('billing:initiate_purchase', args=[self.package.pk]),
            {'phone_number': '0712345678', 'mac': 'AA:BB:CC:DD:EE:FF'},
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        payment = Payment.objects.get(checkout_request_id='tenant-checkout-reused-receipt')
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': payment.checkout_request_id,
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'Amount', 'Value': 100},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'USED123'},
                        ],
                    },
                },
            },
        }

        response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 409)
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertIsNone(payment.raw_callback_payload)
        self.assertEqual(
            PaymentCallbackAudit.objects.get(payment=payment).outcome,
            PaymentCallbackAudit.Outcome.RECEIPT_REUSED,
        )
        stk_query.assert_not_called()

    def test_unknown_checkout_callback_is_audited_without_storing_payload(self):
        callback = {
            'Body': {
                'stkCallback': {
                    'CheckoutRequestID': 'unknown-checkout-identifier',
                    'ResultCode': 1032,
                },
            },
        }
        response = self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        audit = PaymentCallbackAudit.objects.get()
        self.assertEqual(audit.outcome, PaymentCallbackAudit.Outcome.UNKNOWN_CHECKOUT)
        self.assertEqual(audit.result_code, '1032')
        self.assertNotIn('unknown-checkout-identifier', str(audit.__dict__))

        self.client.post(
            '/api/mpesa/callback/',
            data=json.dumps(callback),
            content_type='application/json',
            HTTP_HOST=self.tenant.primary_domain,
            secure=True,
        )
        self.assertEqual(PaymentCallbackAudit.objects.count(), 1)
