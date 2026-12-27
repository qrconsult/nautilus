import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

print('=== 4.2 Strategy Management ===')
from apps.strategies.models import BacktestResult

# Check strategy counts
strategies = ['trend_breakout', 'volatility_squeeze', 'mean_reversion', 'triple_supertrend', 'moderate_trend', 'funding_squeeze']
print('Strategy backtest counts:')
for s in strategies:
    count = BacktestResult.objects.filter(strategy=s).count()
    print(f'  {s}: {count} backtest results')

from apps.strategies.gate import ResearchGate
print(f'\nALL_STRATEGIES: {ResearchGate.ALL_STRATEGIES}')
print(f'strategy_for_mode ALL: {ResearchGate.strategy_for_mode("ALL")}')
print(f'strategy_for_mode AUTO: {ResearchGate.strategy_for_mode("AUTO")}')