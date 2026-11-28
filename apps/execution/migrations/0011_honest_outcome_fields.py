from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('execution', '0009_tradeproposal_macro_regime'),
    ]

    operations = [
        migrations.AddField(
            model_name='tradeproposal',
            name='outcome_entry_type',
            field=models.CharField(blank=True, default='', max_length=12),
        ),
        migrations.AddField(
            model_name='tradeproposal',
            name='outcome_failure_reason',
            field=models.CharField(blank=True, default='', max_length=24),
        ),
    ]
