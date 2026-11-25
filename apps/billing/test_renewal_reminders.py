from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.tenants.models import Tenant, TenantMembership

from .models import PlatformBillingNotice, PlatformPlan, TenantSubscription
from .platform_services import process_platform_billing


@override_settings(
    ALLOWED_HOSTS=['*'], PLATFORM_BASE_DOMAIN='logicisp.test',
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class RenewalReminderTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Remind ISP', slug='remind-isp', primary_domain='remind.logicisp.test')
        self.owner = User.objects.create_user(
            username='remind-owner', email='owner@remind.test', password='x', is_staff_account=True,
        )
        TenantMembership.objects.create(
            tenant=self.tenant, user=self.owner, role=Role.objects.get(name=Role.RoleName.ADMIN),
        )
        self.plan = PlatformPlan.objects.create(code='monthly-r', name='Monthly', price=Decimal('1500.00'))

    def _subscription(self, hours_left):
        now = timezone.now()
        return TenantSubscription.objects.create(
            tenant=self.tenant, plan=self.plan, status=TenantSubscription.Status.ACTIVE,
            current_period_start=now - timedelta(days=30),
            current_period_end=now + timedelta(hours=hours_left),
        )

    def test_one_day_warning_email_is_sent_once_to_the_tenant_admin(self):
        self._subscription(hours_left=23)

        process_platform_billing()
        process_platform_billing()  # a second worker pass must not email again

        kinds = list(PlatformBillingNotice.objects.values_list('kind', flat=True))
        self.assertIn('due-1d', kinds)
        due_1d = [m for m in mail.outbox if 'due in 1 day' in m.subject]
        self.assertEqual(len(due_1d), 1)
        self.assertEqual(due_1d[0].to, ['owner@remind.test'])

    def test_no_warning_when_more_than_three_days_remain(self):
        self._subscription(hours_left=24 * 10)
        process_platform_billing()
        self.assertEqual(PlatformBillingNotice.objects.count(), 0)
