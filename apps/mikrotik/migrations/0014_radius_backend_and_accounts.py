import uuid

import django.db.models.deletion
from django.db import migrations, models

import apps.tenants.fields


def populate_router_nas_identifiers(apps, schema_editor):
    MikroTikRouter = apps.get_model('mikrotik', 'MikroTikRouter')
    database = schema_editor.connection.alias
    for router in MikroTikRouter.objects.using(database).filter(radius_nas_identifier__isnull=True):
        router.radius_nas_identifier = uuid.uuid4()
        router.save(using=database, update_fields=['radius_nas_identifier'])


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0018_payment_platform_commission_amount_and_more'),
        ('mikrotik', '0013_internetsession_tenant_mikrotikjob_tenant_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_nas_identifier',
            field=models.UUIDField(null=True, editable=False),
        ),
        migrations.RunPython(populate_router_nas_identifiers, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='mikrotikrouter',
            name='radius_nas_identifier',
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_shared_secret',
            field=apps.tenants.fields.EncryptedTextField(blank=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_hotspot_password',
            field=apps.tenants.fields.EncryptedTextField(blank=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_vpn_address',
            field=models.GenericIPAddressField(blank=True, null=True, protocol='IPv4', unique=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_vpn_username',
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_vpn_password',
            field=apps.tenants.fields.EncryptedTextField(blank=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_wireguard_private_key',
            field=apps.tenants.fields.EncryptedTextField(blank=True),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='radius_wireguard_public_key',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='mikrotikrouter',
            name='last_radius_activity_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='mikrotiksetup',
            name='access_backend',
            field=models.CharField(
                choices=[
                    ('AGENT', 'On-site agent (legacy)'),
                    ('RADIUS', 'Central RADIUS (no PC agent)'),
                ],
                default='AGENT',
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name='internetsession',
            name='radius_session_id',
            field=models.CharField(blank=True, max_length=128),
        ),
        migrations.CreateModel(
            name='MikroTikRadiusAccount',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('service_type', models.CharField(
                    choices=[('HOTSPOT', 'Hotspot'), ('PPPOE', 'PPPoE')],
                    max_length=8,
                )),
                ('username', models.CharField(max_length=100)),
                ('password', apps.tenants.fields.EncryptedTextField()),
                ('profile_name', models.CharField(blank=True, max_length=100)),
                ('rate_limit', models.CharField(blank=True, max_length=50)),
                ('expires_at', models.DateTimeField(db_index=True)),
                ('is_enabled', models.BooleanField(db_index=True, default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('router', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='radius_accounts',
                    to='mikrotik.mikrotikrouter',
                )),
                ('subscription', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='radius_accounts',
                    to='billing.subscription',
                )),
                ('tenant', models.ForeignKey(
                    default=1,
                    on_delete=django.db.models.deletion.PROTECT,
                    to='tenants.tenant',
                )),
            ],
            options={
                'db_table': 'mikrotik_radiusaccount',
                'indexes': [
                    models.Index(fields=['router', 'is_enabled', 'expires_at'], name='mikrotik_ra_router__31b6c7_idx'),
                ],
                'constraints': [
                    models.UniqueConstraint(
                        fields=('router', 'service_type', 'username'),
                        name='unique_router_radius_account',
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name='internetsession',
            constraint=models.UniqueConstraint(
                condition=~models.Q(radius_session_id=''),
                fields=('router', 'radius_session_id'),
                name='unique_router_radius_session',
            ),
        ),
    ]
