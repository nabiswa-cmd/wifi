from django.db import migrations


ROLE_NAMES = (
    'SUPER_ADMIN',
    'ADMIN',
    'OPERATOR',
    'SUPPORT',
    'FINANCE',
    'SHAREHOLDER',
)

ADMIN_PERMISSIONS = {
    'manage_customers': 'Manage tenant customers',
    'manage_packages': 'Manage tenant internet packages',
    'view_payments': 'View tenant payments',
    'view_reports': 'View tenant reports',
}


def seed_roles_and_permissions(apps, schema_editor):
    Role = apps.get_model('accounts', 'Role')
    Permission = apps.get_model('accounts', 'Permission')
    database = schema_editor.connection.alias

    roles = {
        name: Role.objects.using(database).get_or_create(name=name)[0]
        for name in ROLE_NAMES
    }
    permissions = {
        codename: Permission.objects.using(database).get_or_create(
            codename=codename,
            defaults={'description': description},
        )[0]
        for codename, description in ADMIN_PERMISSIONS.items()
    }
    roles['ADMIN'].permissions.add(*permissions.values())


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_alter_role_name'),
    ]

    operations = [
        migrations.RunPython(seed_roles_and_permissions, migrations.RunPython.noop),
    ]
