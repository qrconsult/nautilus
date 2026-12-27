from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('exchanges', '0007_tradingpair_min_notional'),
        ('execution', '0012_pending_proposal_unique_per_pair'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='account',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='orders',
                to='exchanges.exchangeaccount',
            ),
        ),
        migrations.AddField(
            model_name='order',
            name='symbol',
            field=models.CharField(blank=True, max_length=64),
        ),
    ]
