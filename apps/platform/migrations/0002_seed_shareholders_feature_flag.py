from django.db import migrations


def seed_shareholder_flag(apps, schema_editor):
    FeatureFlag = apps.get_model('platform', 'FeatureFlag')
    FeatureFlag.objects.get_or_create(
        key='SHAREHOLDERS',
        defaults={
            'description': 'Enable the tenant shareholder and revenue portal.',
            'default_enabled': True,
        },
    )


class Migration(migrations.Migration):

    dependencies = [
        ('platform', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed_shareholder_flag, migrations.RunPython.noop),
    ]
