from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('market_data', '0010_candle_contract_package_a'),
    ]

    operations = [
        migrations.AddField(
            model_name='fundinghistory',
            name='event_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='collection_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='source_exchange',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='status',
            field=models.CharField(
                blank=True,
                choices=[('OK', 'OK'), ('MISSING', 'MISSING'), ('ERROR', 'ERROR')],
                max_length=8,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='schema_ingestion_version',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='reason_code',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='fundinghistory',
            name='detail',
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='fundinghistory',
            name='rate',
            field=models.DecimalField(
                blank=True, decimal_places=10, max_digits=14, null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | models.Q(status__in=['OK', 'MISSING', 'ERROR'])
                ),
                name='chk_funding_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(event_timestamp__isnull=True)
                    | models.Q(timestamp=models.F('event_timestamp'))
                ),
                name='chk_funding_ts_mirror',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | (models.Q(status='OK') & models.Q(rate__isnull=False))
                    | (
                        models.Q(status__in=['MISSING', 'ERROR'])
                        & models.Q(rate__isnull=True)
                    )
                ),
                name='chk_funding_rate_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | models.Q(collection_timestamp__isnull=False)
                ),
                name='chk_funding_collection',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(status__isnull=True)
                    | (
                        models.Q(interval_hours__gte=1)
                        & models.Q(interval_hours__lte=24)
                    )
                ),
                name='chk_funding_interval',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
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
                name='chk_funding_ok_provenance',
            ),
        ),
        migrations.AddConstraint(
            model_name='fundinghistory',
            constraint=models.UniqueConstraint(
                condition=(
                    models.Q(status='OK')
                    & models.Q(event_timestamp__isnull=False)
                    & models.Q(collection_timestamp__isnull=False)
                    & models.Q(source_exchange__isnull=False)
                    & models.Q(schema_ingestion_version__isnull=False)
                ),
                fields=('pair', 'event_timestamp'),
                name='uniq_funding_trusted_id',
            ),
        ),
        migrations.AddIndex(
            model_name='fundinghistory',
            index=models.Index(
                fields=['pair', '-event_timestamp'],
                name='idx_funding_event_ts',
            ),
        ),
        migrations.AddIndex(
            model_name='fundinghistory',
            index=models.Index(
                fields=['pair', 'status', '-event_timestamp'],
                name='idx_funding_status_scope',
            ),
        ),
        migrations.AddIndex(
            model_name='fundinghistory',
            index=models.Index(
                fields=['source_exchange', 'schema_ingestion_version', '-collection_timestamp'],
                name='idx_funding_source_ver',
            ),
        ),
    ]
