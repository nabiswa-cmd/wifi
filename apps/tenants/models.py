from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.core.validators import MaxValueValidator, MinValueValidator

from .context import get_current_tenant
from .fields import EncryptedTextField
from .managers import TenantScopedManager


class Tenant(models.Model):
    class Status(models.TextChoices):
        TRIAL = 'TRIAL', 'Trial'
        ACTIVE = 'ACTIVE', 'Active'
        SUSPENDED = 'SUSPENDED', 'Suspended'
        CLOSED = 'CLOSED', 'Closed'

    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=100, unique=True)
    primary_domain = models.CharField(max_length=253, unique=True, null=True, blank=True)
    country = models.CharField(max_length=2, blank=True)
    currency = models.CharField(max_length=10, default='KES')
    timezone = models.CharField(max_length=64, default='Africa/Nairobi')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.TRIAL, db_index=True)
    platform_commission_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default='5.00',
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text='Percentage retained by LOGIC ISP from each successful tenant payment.',
    )
    trial_ends_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tenants_tenant'
        ordering = ['name']

    def __str__(self):
        return self.name


class TenantScopedModel(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        related_tenant_ids = set()
        for field in self._meta.concrete_fields:
            if field.name == 'tenant' or not (
                field.is_relation and (field.many_to_one or field.one_to_one)
            ):
                continue
            related_model = field.remote_field.model
            try:
                related_model._meta.get_field('tenant')
            except FieldDoesNotExist:
                continue
            related_id = getattr(self, field.attname)
            if related_id is not None:
                related_tenant_ids.add(
                    related_model._base_manager.values_list('tenant_id', flat=True).get(pk=related_id)
                )

        if len(related_tenant_ids) > 1:
            raise ValidationError('Related records must belong to the same tenant.')

        tenant = get_current_tenant()
        related_tenant_id = next(iter(related_tenant_ids), None)
        if tenant is not None:
            if related_tenant_id is not None and related_tenant_id != tenant.pk:
                raise ValidationError('Related records must belong to the active tenant.')
            if self.pk is not None:
                existing_tenant_id = type(self)._base_manager.filter(pk=self.pk).values_list(
                    'tenant_id', flat=True,
                ).first()
                if existing_tenant_id is not None and existing_tenant_id != tenant.pk:
                    raise ValidationError('Records owned by another tenant cannot be changed.')
            tenant_id = tenant.pk
        else:
            tenant_id = related_tenant_id or self.tenant_id

        previous_tenant_id = self.tenant_id
        self.tenant_id = tenant_id
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and previous_tenant_id != tenant_id:
            kwargs['update_fields'] = set(update_fields) | {'tenant'}
        super().save(*args, **kwargs)


class TenantOwnedModel(TenantScopedModel):
    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT, default=1)

    objects = TenantScopedManager()

    class Meta:
        abstract = True


class TenantMembership(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tenant_memberships',
    )
    role = models.ForeignKey('accounts.Role', on_delete=models.PROTECT, related_name='tenant_memberships')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'tenants_membership'
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'user'], name='unique_tenant_membership'),
        ]
        indexes = [models.Index(fields=['user', 'is_active'])]

    def __str__(self):
        return f'{self.user} @ {self.tenant} ({self.role})'


class TenantSignupVerification(models.Model):
    email = models.EmailField(max_length=254, unique=True)
    business_name = models.CharField(max_length=150, blank=True, default='')
    owner_name = models.CharField(max_length=150)
    password_hash = models.CharField(max_length=128)
    otp_hash = models.CharField(max_length=128)
    otp_expires_at = models.DateTimeField()
    last_sent_at = models.DateTimeField()
    send_window_started_at = models.DateTimeField()
    sent_in_window = models.PositiveSmallIntegerField(default=1)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'tenants_signupverification'
        indexes = [models.Index(fields=['otp_expires_at'])]

    def __str__(self):
        return f'Tenant signup verification for {self.email}'


class TenantDarajaSettings(models.Model):
    class Environment(models.TextChoices):
        SANDBOX = 'sandbox', 'Sandbox'
        PRODUCTION = 'production', 'Production'

    class AccountType(models.TextChoices):
        TILL = 'TILL', 'Buy Goods Till'
        PAYBILL = 'PAYBILL', 'Paybill'

    tenant = models.OneToOneField(
        Tenant, on_delete=models.CASCADE, related_name='daraja_settings',
    )
    environment = models.CharField(max_length=12, choices=Environment.choices, default=Environment.SANDBOX)
    account_type = models.CharField(max_length=8, choices=AccountType.choices, default=AccountType.TILL)
    shortcode = models.CharField(max_length=32, blank=True)
    till_number = models.CharField(max_length=32, blank=True)
    consumer_key = EncryptedTextField(blank=True)
    consumer_secret = EncryptedTextField(blank=True)
    passkey = EncryptedTextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tenants_darajasettings'
        verbose_name = 'Tenant Daraja settings'
        verbose_name_plural = 'Tenant Daraja settings'

    def __str__(self):
        return f'Daraja settings for {self.tenant}'


class TenantPayoutProfile(models.Model):
    class Method(models.TextChoices):
        MPESA = 'MPESA', 'M-Pesa'
        BANK = 'BANK', 'Bank transfer'
        OTHER = 'OTHER', 'Other'

    tenant = models.OneToOneField(
        Tenant, on_delete=models.CASCADE, related_name='payout_profile',
    )
    method = models.CharField(max_length=8, choices=Method.choices, default=Method.MPESA)
    recipient_name = models.CharField(max_length=150, blank=True)
    destination = EncryptedTextField(blank=True)
    bank_name = models.CharField(max_length=100, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'tenants_payoutprofile'
        verbose_name = 'Tenant payout profile'
        verbose_name_plural = 'Tenant payout profiles'

    def clean(self):
        super().clean()
        errors = {}
        if not self.recipient_name.strip():
            errors['recipient_name'] = 'Enter the account holder or recipient name.'
        if not self.destination.strip():
            errors['destination'] = 'Enter the number or account details for manual settlement.'
        if self.method == self.Method.BANK and not self.bank_name.strip():
            errors['bank_name'] = 'Enter the bank name for bank transfers.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.get_method_display()} payout for {self.tenant}'
