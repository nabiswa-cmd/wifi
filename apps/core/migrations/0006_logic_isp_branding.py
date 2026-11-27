from django.db import migrations


def set_logic_isp_branding(apps, schema_editor):
    SystemSettings = apps.get_model('core', 'SystemSettings')
    settings = SystemSettings.objects.filter(pk=1).first()
    if settings:
        settings.business_name = 'LOGIC ISP'
        settings.save(update_fields=['business_name'])


def restore_previous_branding(apps, schema_editor):
    SystemSettings = apps.get_model('core', 'SystemSettings')
    settings = SystemSettings.objects.filter(pk=1).first()
    if settings:
        settings.business_name = 'NABISWA WIFI'
        settings.save(update_fields=['business_name'])


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0005_timeadjustmentrequest'),
    ]

    operations = [
        migrations.RunPython(set_logic_isp_branding, restore_previous_branding),
    ]
