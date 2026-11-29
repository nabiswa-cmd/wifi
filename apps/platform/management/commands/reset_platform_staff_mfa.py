from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.platform.models import PlatformAuditEvent, PlatformStaff


class Command(BaseCommand):
    help = 'Require a platform staff member to enroll a new authenticator.'

    def add_arguments(self, parser):
        parser.add_argument('username')

    def handle(self, *args, **options):
        user_model = get_user_model()
        try:
            user = user_model._base_manager.get(username=options['username'])
        except user_model.DoesNotExist as exc:
            raise CommandError('No user exists with that username.') from exc

        try:
            staff = PlatformStaff.objects.get(user=user, is_active=True)
        except PlatformStaff.DoesNotExist as exc:
            raise CommandError('The user is not an active platform staff member.') from exc

        staff.totp_secret = ''
        staff.totp_enabled = False
        staff.totp_last_step = -1
        staff.save(update_fields=[
            'totp_secret', 'totp_enabled', 'totp_last_step', 'updated_at',
        ])
        PlatformAuditEvent.objects.create(
            action='platform.mfa.reset',
            target_model='PlatformStaff',
            target_id=str(staff.pk),
            reason='Authenticator recovery through manage.py.',
            metadata={'username': user.get_username()},
        )
        self.stdout.write(self.style.SUCCESS(
            f'MFA reset for {user.get_username()}; they must enroll a new authenticator on next sign-in.'
        ))
