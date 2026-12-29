from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('exchanges', '0009_alter_exchangeaccount_exchange_id'),
        ('market_data', '0009_liquidity_hunter'),
    ]

    operations = [
        migrations.AddField(
            model_name='candle',
            name='event_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='candle',
            name='collection_timestamp',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='candle',
            name='source_exchange',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name='candle',
            name='status',
            field=models.CharField(blank=True, max_length=8, null=True, choices=[('OK', 'OK')]),
        ),
        migrations.AddField(
            model_name='candle',
            name='schema_ingestion_version',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.CreateModel(
            name='CandleObservation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('timeframe', models.CharField(
                    choices=[('5m', '5 минут'), ('15m', '15 минут'), ('1h', '1 час'), ('4h', '4 часа'), ('1d', '1 день')],
                    max_length=8,
                )),
                ('event_timestamp', models.DateTimeField(blank=True, null=True)),
                ('collection_timestamp', models.DateTimeField()),
                ('source_exchange', models.CharField(blank=True, max_length=32, null=True)),
                ('status', models.CharField(choices=[('MISSING', 'MISSING'), ('ERROR', 'ERROR')], max_length=8)),
                ('schema_ingestion_version', models.CharField(blank=True, max_length=32, null=True)),
                ('reason_code', models.CharField(blank=True, max_length=64, null=True)),
                ('detail', models.TextField(blank=True, null=True)),
                ('pair', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='candle_observations',
                    to='exchanges.tradingpair',
                )),
            ],
            options={
                'verbose_name': 'Наблюдение Candle (MISSING/ERROR)',
                'verbose_name_plural': 'Наблюдения Candle (MISSING/ERROR)',
            },
        ),
        migrations.AddConstraint(
            model_name='candle',
            constraint=models.CheckConstraint(
                condition=models.Q(status__isnull=True) | models.Q(status='OK'),
                name='chk_candle_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='candle',
            constraint=models.CheckConstraint(
                condition=models.Q(event_timestamp__isnull=True) | models.Q(timestamp=models.F('event_timestamp')),
                name='chk_candle_ts_mirror',
            ),
        ),
        migrations.AddConstraint(
            model_name='candle',
            constraint=models.UniqueConstraint(
                condition=(
                    models.Q(status='OK')
                    & models.Q(event_timestamp__isnull=False)
                    & models.Q(collection_timestamp__isnull=False)
                    & models.Q(source_exchange__isnull=False)
                    & models.Q(schema_ingestion_version__isnull=False)
                ),
                fields=('pair', 'timeframe', 'event_timestamp'),
                name='uniq_candle_trusted_id',
            ),
        ),
        migrations.AddConstraint(
            model_name='candleobservation',
            constraint=models.CheckConstraint(
                condition=models.Q(status__in=['MISSING', 'ERROR']),
                name='chk_candle_obs_status',
            ),
        ),
        migrations.AddConstraint(
            model_name='candleobservation',
            constraint=models.CheckConstraint(
                condition=models.Q(timeframe__in=['5m', '15m', '1h', '4h', '1d']),
                name='chk_candle_obs_timeframe',
            ),
        ),
        migrations.AddIndex(
            model_name='candle',
            index=models.Index(fields=['pair', 'timeframe', '-event_timestamp'], name='idx_candle_event_ts'),
        ),
        migrations.AddIndex(
            model_name='candle',
            index=models.Index(fields=['pair', 'timeframe', 'status', '-event_timestamp'], name='idx_candle_status_scope'),
        ),
        migrations.AddIndex(
            model_name='candle',
            index=models.Index(fields=['source_exchange', 'schema_ingestion_version', '-collection_timestamp'], name='idx_candle_source_ver'),
        ),
        migrations.AddIndex(
            model_name='candleobservation',
            index=models.Index(fields=['pair', 'timeframe', '-event_timestamp'], name='idx_candle_obs_scope'),
        ),
        migrations.AddIndex(
            model_name='candleobservation',
            index=models.Index(fields=['pair', 'timeframe', 'status', '-event_timestamp'], name='idx_candle_obs_status'),
        ),
        migrations.AddIndex(
            model_name='candleobservation',
            index=models.Index(fields=['source_exchange', '-collection_timestamp'], name='idx_candle_obs_source'),
        ),
    ]
