from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.platform.models import PlatformAuditEvent, PlatformStaff


class Command(BaseCommand):
    help = 'Grant an existing Django superuser access to the platform host.'

    def add_arguments(self, parser):
        parser.add_argument('username')
        parser.add_argument(
            '--role',
            choices=PlatformStaff.Role.values,
            default=PlatformStaff.Role.OWNER,
        )

    def handle(self, *args, **options):
        user_model = get_user_model()
        try:
            user = user_model._base_manager.get(username=options['username'])
        except user_model.DoesNotExist as exc:
            raise CommandError('No user exists with that username.') from exc
        if not user.is_superuser or not user.is_active:
            raise CommandError('Only an active Django superuser can be provisioned.')

        user.is_staff = True
        user.is_staff_account = True
        user.save(update_fields=['is_staff', 'is_staff_account'])
        staff, created = PlatformStaff.objects.update_or_create(
            user=user,
            defaults={'role': options['role'], 'is_active': True},
        )
        PlatformAuditEvent.objects.create(
            action='platform.staff.provisioned' if created else 'platform.staff.role_updated',
            target_model='PlatformStaff',
            target_id=str(staff.pk),
            reason='Provisioned by the manage.py platform staff command.',
            metadata={'username': user.get_username(), 'role': staff.role},
        )
        action = 'Provisioned' if created else 'Updated'
        self.stdout.write(self.style.SUCCESS(
            f'{action} platform access for {user.get_username()} ({staff.get_role_display()}). '
            'They must enroll in authenticator-based two-factor authentication at first sign-in.'
        ))
