from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('market_data', '0011_fundinghistory_contract_package_a'),
    ]

    operations = [
        migrations.AddField(
            model_name='openinteresthistory',
            name='event_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='collection_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='source_exchange',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='status',
            field=models.CharField(
                blank=True,
                choices=[('OK', 'OK'), ('MISSING', 'MISSING'), ('ERROR', 'ERROR')],
                max_length=8,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='schema_ingestion_version',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='reason_code',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='openinteresthistory',
            name='detail',
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='openinteresthistory',
            name='open_interest',
            field=models.DecimalField(
                blank=True, decimal_places=4, max_digits=24, null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | models.Q(status__in=['OK', 'MISSING', 'ERROR'])
                ),
                name='chk_oi_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(event_timestamp__isnull=True)
                    | models.Q(timestamp=models.F('event_timestamp'))
                ),
                name='chk_oi_ts_mirror',
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | (
                        models.Q(status='OK')
                        & models.Q(open_interest__isnull=False)
                    )
                    | (
                        models.Q(status__in=['MISSING', 'ERROR'])
                        & models.Q(open_interest__isnull=True)
                        & models.Q(open_interest_usd__isnull=True)
                        & models.Q(mark_price__isnull=True)
                    )
                ),
                name='chk_oi_value_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | models.Q(collection_timestamp__isnull=False)
                ),
                name='chk_oi_collection',
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | models.Q(status__in=['MISSING', 'ERROR'])
                    | (
                        models.Q(event_timestamp__isnull=False)
                        & models.Q(collection_timestamp__isnull=False)
                        & models.Q(source_exchange__isnull=False)
                        & models.Q(schema_ingestion_version__isnull=False)
                    )
                ),
                name='chk_oi_ok_provenance',
            ),
        ),
        migrations.AddConstraint(
            model_name='openinteresthistory',
            constraint=models.UniqueConstraint(
                condition=(
                    models.Q(status='OK')
                    & models.Q(event_timestamp__isnull=False)
                    & models.Q(collection_timestamp__isnull=False)
                    & models.Q(source_exchange__isnull=False)
                    & models.Q(schema_ingestion_version__isnull=False)
                ),
                fields=('pair', 'event_timestamp'),
                name='uniq_oi_trusted_id',
            ),
        ),
        migrations.AddIndex(
            model_name='openinteresthistory',
            index=models.Index(
                fields=['pair', '-event_timestamp'],
                name='idx_oi_event_ts',
            ),
        ),
        migrations.AddIndex(
            model_name='openinteresthistory',
            index=models.Index(
                fields=['pair', 'status', '-event_timestamp'],
                name='idx_oi_status_scope',
            ),
        ),
        migrations.AddIndex(
            model_name='openinteresthistory',
            index=models.Index(
                fields=['source_exchange', 'schema_ingestion_version', '-collection_timestamp'],
                name='idx_oi_source_ver',
            ),
        ),
    ]
