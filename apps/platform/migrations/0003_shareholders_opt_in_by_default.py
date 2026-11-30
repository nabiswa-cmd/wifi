from django.db import migrations
from django.utils import timezone


def disable_shareholders_by_default(apps, schema_editor):
    FeatureFlag = apps.get_model('platform', 'FeatureFlag')
    FeatureFlag.objects.filter(key='SHAREHOLDERS').update(
        default_enabled=False,
        updated_at=timezone.now(),
    )


def restore_shareholders_default(apps, schema_editor):
    FeatureFlag = apps.get_model('platform', 'FeatureFlag')
    FeatureFlag.objects.filter(key='SHAREHOLDERS').update(
        default_enabled=True,
        updated_at=timezone.now(),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('platform', '0002_seed_shareholders_feature_flag'),
    ]

    operations = [
        migrations.RunPython(
            disable_shareholders_by_default,
            restore_shareholders_default,
        ),
    ]
