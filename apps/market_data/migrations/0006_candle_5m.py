from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('market_data', '0005_geopoliticalevent_macroseriespoint')]
    operations = [
        migrations.AlterField(
            model_name='candle', name='timeframe',
            field=models.CharField(max_length=8, default='1h', choices=[
                ('5m', '5 минут'), ('15m', '15 минут'), ('1h', '1 час'),
                ('4h', '4 часа'), ('1d', '1 день'),
            ]),
        ),
    ]
