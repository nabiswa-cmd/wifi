from .models import PlatformStaff


def login_as_platform_owner(client, user):
    PlatformStaff.objects.update_or_create(
        user=user,
        defaults={
            'role': PlatformStaff.Role.OWNER,
            'is_active': True,
            'totp_enabled': True,
        },
    )
    client.force_login(user)
    session = client.session
    session['platform_mfa_user_id'] = user.pk
    session.save()
