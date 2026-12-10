from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0012_customerportalconfiguration_draft_business_name_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='customerportalconfiguration',
            name='draft_background_image',
            field=models.ImageField(
                blank=True,
                null=True,
                upload_to='tenant_portals/draft/backgrounds/',
            ),
        ),
    ]
