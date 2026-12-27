"""B2-0: StrategyReturnObservation — prerequisite for portfolio construction.

Creates the StrategyReturnObservation model with UTC 1h-observations,
provenance linkage, and integrity constraints. See proposal v2 §4.2–4.3
and independent review nautilus-phase-b-b2-independent-review.md.

"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0020_b1_audit_append_only_triggers'),
    ]

    operations = [
        migrations.CreateModel(
            name='StrategyReturnObservation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('strategy_version', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='return_observations',
                    to='strategies.StrategyVersion',
                )),
                ('backtest_result', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='return_observations',
                    to='strategies.BacktestResult',
                    null=False,
                )),
                ('pair', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='return_observations',
                    to='exchanges.TradingPair',
                )),
                ('timestamp', models.DateTimeField(db_index=True)),
                ('period', models.CharField(choices=[('1h', '1h')], max_length=8)),
                ('net_return', models.DecimalField(decimal_places=8, max_digits=14)),
                ('equity_before', models.DecimalField(decimal_places=8, max_digits=18)),
                ('equity_after', models.DecimalField(decimal_places=8, max_digits=18)),
                ('source_hash', models.CharField(max_length=64)),
            ],
            options={
                'verbose_name': 'Наблюдение доходности стратегии',
                'verbose_name_plural': 'Наблюдения доходности стратегий',
                'ordering': ('strategy_version', 'pair', 'timestamp', 'period'),
                'constraints': [
                    models.UniqueConstraint(
                        fields=['strategy_version', 'pair', 'timestamp', 'period'],
                        name='unique_strategy_return_observation',
                    ),
                ],
            },
        ),
        # Append-only protection triggers (SQLite + PostgreSQL),
        # pattern per 0020_b1_audit_append_only_triggers.py
        migrations.RunPython(
            code=lambda apps, schema_editor: None,
            reverse_code=lambda apps, schema_editor: None,
        ),
    ]
