import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.billing.models import Subscription, TenantSubscription
from apps.billing.utils import normalize_phone_number
from apps.customers.models import Customer
from apps.tenants.models import Tenant

from . import providers
from .models import SmsFeaturePayment, SmsMessage, SmsRecipient

logger = logging.getLogger(__name__)

MAX_TEXT_LENGTH = 459            # three 153-character segments
BATCH_SIZE = 100                 # numbers per provider request
MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(seconds=60)


class SmsError(Exception):
    """A problem the staff member can fix; the message is safe to show."""


def message_prefix(tenant):
    # The sender ID is shared by the whole platform, so every text starts with the
    # tenant's own name. This also stops one tenant impersonating another.
    return f'{tenant.name[:30].strip()}: '


def build_text(tenant, body):
    return f'{message_prefix(tenant)}{body.strip()}'


def segments(text):
    length = len(text)
    return 1 if length <= 160 else -(-length // 153)


def tenant_may_send(tenant, now=None):
    now = now or timezone.now()
    if tenant.status not in (Tenant.Status.TRIAL, Tenant.Status.ACTIVE):
        return False
    return not TenantSubscription.objects.filter(
        tenant_id=tenant.pk,
        status__in=[
            TenantSubscription.Status.TRIAL,
            TenantSubscription.Status.ACTIVE,
            TenantSubscription.Status.PAST_DUE,
        ],
        current_period_end__lte=now,
    ).exists()


def tenant_sms_activation(tenant, now=None):
    now = now or timezone.now()
    return SmsFeaturePayment._base_manager.filter(
        tenant=tenant,
        status=SmsFeaturePayment.Status.PAID,
        activated_until__gt=now,
    ).order_by('-activated_until').first()


def audience_numbers(tenant, audience, custom_numbers='', now=None):
    """Return a sorted list of normalised numbers (254XXXXXXXXX) for this tenant only."""
    now = now or timezone.now()
    if audience == SmsMessage.Audience.CUSTOM:
        numbers = set()
        for raw in str(custom_numbers).replace(',', '\n').split():
            normalised = normalize_phone_number(raw)
            if not normalised:
                raise SmsError(f'"{raw}" is not a valid Kenyan mobile number.')
            numbers.add(normalised)
        return sorted(numbers)

    customers = Customer._base_manager.filter(tenant=tenant).exclude(
        status=Customer.Status.BLOCKED,
    ).exclude(phone_number='')
    live = Subscription._base_manager.filter(
        tenant=tenant, status=Subscription.Status.ACTIVE, expiry_time__gt=now,
    )
    if audience == SmsMessage.Audience.ACTIVE:
        customers = customers.filter(pk__in=live.values('customer_id'))
    elif audience == SmsMessage.Audience.EXPIRING:
        customers = customers.filter(
            pk__in=live.filter(expiry_time__lte=now + timedelta(hours=24)).values('customer_id'),
        )
    elif audience == SmsMessage.Audience.EXPIRED:
        ever = Subscription._base_manager.filter(tenant=tenant).values('customer_id')
        customers = customers.filter(pk__in=ever).exclude(pk__in=live.values('customer_id'))
    elif audience != SmsMessage.Audience.ALL:
        raise SmsError('Choose who should receive the message.')

    numbers = set()
    for phone in customers.values_list('phone_number', flat=True):
        normalised = normalize_phone_number(phone)
        if normalised:
            numbers.add(normalised)
    return sorted(numbers)


def sent_in_last_day(tenant, now=None):
    now = now or timezone.now()
    return SmsRecipient._base_manager.filter(
        tenant=tenant, message__created_at__gte=now - timedelta(hours=24),
    ).count()


def queue_message(tenant, user, audience, body, custom_numbers='', idempotency_key=None, now=None):
    """Validate and queue a message. Returns (message, created)."""
    now = now or timezone.now()
    body = (body or '').strip()
    if not body:
        raise SmsError('Type a message to send.')
    text = build_text(tenant, body)
    if len(text) > MAX_TEXT_LENGTH:
        raise SmsError(
            f'The message is too long. Keep it under {MAX_TEXT_LENGTH - len(message_prefix(tenant))} characters.'
        )
    if not providers.is_configured():
        raise SmsError('SMS is not set up on this platform yet. Ask the platform operator.')
    if not tenant_may_send(tenant, now):
        raise SmsError('SMS is unavailable while your platform subscription is inactive.')
    if not tenant_sms_activation(tenant, now):
        raise SmsError('Activate SMS for 24 hours before sending a message.')

    if idempotency_key:
        existing = SmsMessage._base_manager.filter(tenant=tenant, idempotency_key=idempotency_key).first()
        if existing:
            return existing, False

    numbers = audience_numbers(tenant, audience, custom_numbers, now)
    if not numbers:
        raise SmsError('No customers match that choice, so nothing was sent.')
    per_message = getattr(settings, 'SMS_MAX_RECIPIENTS_PER_MESSAGE', 1000)
    if len(numbers) > per_message:
        raise SmsError(f'That is {len(numbers)} recipients; the limit per message is {per_message}.')
    daily = getattr(settings, 'SMS_DAILY_LIMIT_PER_TENANT', 2000)
    used = sent_in_last_day(tenant, now)
    if used + len(numbers) > daily:
        raise SmsError(
            f'This would exceed your daily limit of {daily} messages ({used} already used in the last 24 hours).'
        )

    kwargs = {'idempotency_key': idempotency_key} if idempotency_key else {}
    try:
        with transaction.atomic():
            message = SmsMessage.objects.create(
                tenant=tenant, created_by=user, audience=audience, body=body,
                full_text=text, recipient_count=len(numbers), **kwargs,
            )
            SmsRecipient.objects.bulk_create([
                SmsRecipient(tenant=tenant, message=message, phone_number=number)
                for number in numbers
            ])
    except IntegrityError:
        existing = SmsMessage._base_manager.filter(tenant=tenant, idempotency_key=idempotency_key).first()
        if existing:
            return existing, False
        raise
    return message, True


def process_queue(now=None, limit_messages=20):
    """Send queued recipients. Safe to run repeatedly and from several workers."""
    now = now or timezone.now()
    if not providers.is_configured():
        return 0
    processed = 0
    message_ids = list(
        SmsMessage._base_manager.filter(
            status__in=[SmsMessage.Status.QUEUED, SmsMessage.Status.SENDING],
        ).order_by('created_at').values_list('pk', flat=True)[:limit_messages]
    )
    for message_id in message_ids:
        message = SmsMessage._base_manager.select_related('tenant').get(pk=message_id)
        if not tenant_may_send(message.tenant, now):
            SmsRecipient._base_manager.filter(
                message=message, status=SmsRecipient.Status.QUEUED,
            ).update(status=SmsRecipient.Status.FAILED, error='Platform subscription inactive.')
            message.error = 'Platform subscription inactive.'
            message.save(update_fields=['error', 'updated_at'])
            message.refresh_status()
            continue
        if not tenant_sms_activation(message.tenant, now):
            SmsRecipient._base_manager.filter(
                message=message, status=SmsRecipient.Status.QUEUED,
            ).update(status=SmsRecipient.Status.FAILED, error='24-hour SMS activation expired.')
            message.error = '24-hour SMS activation expired.'
            message.save(update_fields=['error', 'updated_at'])
            message.refresh_status()
            continue
        processed += _send_pending(message, now)
        message.refresh_status()
    return processed


def _send_pending(message, now):
    sent = 0
    while True:
        with transaction.atomic():
            batch = list(
                SmsRecipient._base_manager.select_for_update().filter(
                    message=message,
                    status=SmsRecipient.Status.QUEUED,
                    attempts__lt=MAX_ATTEMPTS,
                ).exclude(last_attempt_at__gt=now - RETRY_AFTER).order_by('pk')[:BATCH_SIZE]
            )
            if not batch:
                break
            ids = [r.pk for r in batch]
            SmsRecipient._base_manager.filter(pk__in=ids).update(
                attempts=F('attempts') + 1, last_attempt_at=now,
            )
        numbers = [f'+{r.phone_number}' for r in batch]
        try:
            results = providers.send_batch(numbers, message.full_text)
        except providers.SmsProviderError as exc:
            logger.warning('SMS batch for message %s failed: %s', message.pk, exc)
            _record_batch_error(batch, str(exc))
            break
        by_number = {r.phone_number.lstrip('+'): r for r in results}
        for recipient in batch:
            result = by_number.get(recipient.phone_number)
            if result is None:
                _fail_or_retry(recipient, 'No result returned for this number.')
            elif result.accepted:
                SmsRecipient._base_manager.filter(pk=recipient.pk).update(
                    status=SmsRecipient.Status.SENT, provider_status=result.status,
                    provider_message_id=result.message_id, cost=result.cost, error='',
                )
                sent += 1
            else:
                # A per-number rejection (bad number, blocked, etc.) will not improve on retry.
                SmsRecipient._base_manager.filter(pk=recipient.pk).update(
                    status=SmsRecipient.Status.FAILED, provider_status=result.status,
                    error=(result.status or 'Rejected by provider')[:255],
                )
    return sent


def _record_batch_error(batch, error):
    for recipient in batch:
        _fail_or_retry(recipient, error)


def _fail_or_retry(recipient, error):
    recipient.refresh_from_db()
    if recipient.attempts >= MAX_ATTEMPTS:
        SmsRecipient._base_manager.filter(pk=recipient.pk).update(
            status=SmsRecipient.Status.FAILED, error=error[:255],
        )
    else:
        SmsRecipient._base_manager.filter(pk=recipient.pk).update(error=error[:255])
