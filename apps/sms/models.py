"""
Tenant SMS: a tenant's staff send text messages to that tenant's own customers.

One platform-wide SMS provider account is configured by the operator (see the
SMS_* settings). Each tenant only ever sees and sends to its own customers, and
every message is stored so there is a record of who sent what, to whom.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.tenants.models import TenantOwnedModel


class SmsMessage(TenantOwnedModel):
    class Audience(models.TextChoices):
        ALL = 'ALL', 'All customers'
        ACTIVE = 'ACTIVE', 'Customers with an active package'
        EXPIRING = 'EXPIRING', 'Packages expiring within 24 hours'
        EXPIRED = 'EXPIRED', 'Customers whose package has expired'
        CUSTOM = 'CUSTOM', 'Specific phone numbers'

    class Status(models.TextChoices):
        QUEUED = 'QUEUED', 'Queued'
        SENDING = 'SENDING', 'Sending'
        SENT = 'SENT', 'Sent'
        PARTIAL = 'PARTIAL', 'Partly sent'
        FAILED = 'FAILED', 'Failed'

    # Stops a double-click or a browser resubmit from sending the same message twice.
    idempotency_key = models.UUIDField(default=uuid.uuid4, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='sms_messages',
    )
    audience = models.CharField(max_length=10, choices=Audience.choices)
    body = models.TextField(help_text='The text typed by staff, before the business name prefix.')
    full_text = models.TextField(help_text='Exactly what recipients receive.')
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True)
    recipient_count = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sms_message'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'idempotency_key'], name='unique_sms_key_per_tenant'),
        ]

    def __str__(self):
        return f'SMS {self.pk} ({self.status})'

    def refresh_status(self):
        """Derive the message status from its recipients."""
        counts = dict(
            self.recipients.values_list('status').annotate(n=models.Count('pk')).values_list('status', 'n')
        )
        queued = counts.get(SmsRecipient.Status.QUEUED, 0)
        sent = counts.get(SmsRecipient.Status.SENT, 0)
        failed = counts.get(SmsRecipient.Status.FAILED, 0)
        if queued:
            status = self.Status.SENDING if (sent or failed) else self.Status.QUEUED
        elif sent and failed:
            status = self.Status.PARTIAL
        elif sent:
            status = self.Status.SENT
        else:
            status = self.Status.FAILED
        if status != self.status:
            self.status = status
            self.save(update_fields=['status', 'updated_at'])


class SmsRecipient(TenantOwnedModel):
    class Status(models.TextChoices):
        QUEUED = 'QUEUED', 'Queued'
        SENT = 'SENT', 'Accepted by provider'
        FAILED = 'FAILED', 'Failed'

    message = models.ForeignKey(SmsMessage, on_delete=models.CASCADE, related_name='recipients')
    phone_number = models.CharField(max_length=20)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_attempt_at = models.DateTimeField(blank=True, null=True)
    provider_status = models.CharField(max_length=60, blank=True)
    provider_message_id = models.CharField(max_length=100, blank=True)
    cost = models.CharField(max_length=30, blank=True)
    error = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = 'sms_recipient'
        constraints = [
            models.UniqueConstraint(fields=['message', 'phone_number'], name='unique_sms_recipient'),
        ]
        indexes = [models.Index(fields=['status', 'last_attempt_at'])]

    def __str__(self):
        return f'{self.phone_number} ({self.status})'


class SmsFeaturePricing(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    daily_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Whole KES amount a tenant pays to activate bulk SMS for 24 hours. Set to 0 to disable paid activation.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sms_feature_pricing'
        verbose_name = 'SMS activation price'
        verbose_name_plural = 'SMS activation price'

    def clean(self):
        super().clean()
        if self.daily_price < 0 or self.daily_price != self.daily_price.to_integral_value():
            raise ValidationError({
                'daily_price': 'Set a non-negative whole-number price in KES.',
            })

    @classmethod
    def get_solo(cls):
        pricing, _ = cls.objects.get_or_create(pk=1)
        return pricing

    def __str__(self):
        return f'24-hour SMS activation: KES {self.daily_price}'


class SmsFeaturePayment(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Waiting for M-Pesa'
        VERIFYING = 'VERIFYING', 'Verifying payment'
        PAID = 'PAID', 'Active'
        FAILED = 'FAILED', 'Not paid'
        REJECTED = 'REJECTED', 'Rejected'

    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.PROTECT,
        related_name='sms_feature_payments',
    )
    phone_number = models.CharField(max_length=12)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    checkout_request_id = models.CharField(max_length=64, unique=True, blank=True, null=True)
    merchant_request_id = models.CharField(max_length=64, blank=True)
    callback_result_code = models.CharField(max_length=16, blank=True)
    callback_amount = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    mpesa_receipt_number = models.CharField(max_length=32, unique=True, blank=True, null=True)
    rejection_reason = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    verification_attempts = models.PositiveIntegerField(default=0)
    last_verification_at = models.DateTimeField(blank=True, null=True)
    verified_at = models.DateTimeField(blank=True, null=True)
    activated_until = models.DateTimeField(blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sms_feature_payment'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant'],
                condition=Q(status__in=['PENDING', 'VERIFYING']),
                name='unique_sms_activation_inflight_per_tenant',
            ),
        ]
        indexes = [models.Index(fields=['status', 'last_verification_at'])]

    @property
    def is_active(self):
        return (
            self.status == self.Status.PAID
            and self.activated_until is not None
            and self.activated_until > timezone.now()
        )

    def __str__(self):
        return f'SMS activation for {self.tenant} ({self.status})'
