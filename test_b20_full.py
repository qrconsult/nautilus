import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

from django.db import IntegrityError
from apps.strategies.models import StrategyReturnObservation, StrategyVersion, BacktestResult, Strategy
from apps.exchanges.models import TradingPair
from decimal import Decimal
import hashlib, json
from datetime import datetime, timezone

# Use existing Strategy (id=1, key='test-strat')
strat = Strategy.objects.get(id=1)
print('Using existing Strategy:', strat.id, strat.key, strat.name)

# Create StrategyVersion with version_number=3 (1 and 2 already exist)
sv = StrategyVersion.objects.create(version_number=3, strategy=strat)
print('Created StrategyVersion:', sv.id, sv.version_number)

tp = TradingPair.objects.first()
br = BacktestResult.objects.first()

print('\n=== Test 1: Create observation (save computes hash) ===')
# Use proper datetime objects
ts = datetime(2024, 1, 1, 1, 0, 0)  # naive datetime
obs = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp=ts,
    period='1h',
    net_return=Decimal('0.05'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10050.00')
)
obs.save()  # save() computes source_hash
print(f'Created observation: id={obs.id}')
print(f'source_hash: {obs.source_hash}')

# Verify the hash manually
data = (
    str(obs.strategy_version_id),
    str(obs.backtest_result_id),
    obs.timestamp.isoformat() if obs.timestamp else '',
    str(obs.equity_before),
    str(obs.equity_after),
)
expected_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
print(f'Expected hash: {expected_hash}')
print(f'Actual hash:   {obs.source_hash}')
print(f'Hash match: {expected_hash == obs.source_hash}')

print('\n=== Test 2: Update should be blocked (append-only) ===')
try:
    obs.net_return = Decimal('0.06')
    obs.save()
    print('ERROR: Update succeeded - should have failed!')
except Exception as e:
    print(f'Update correctly blocked: {type(e).__name__}: {e}')

print('\n=== Test 3: Delete should be blocked (append-only) ===')
try:
    obs.delete()
    print('ERROR: Delete succeeded - should have failed!')
except Exception as e:
    print(f'Delete correctly blocked: {type(e).__name__}')

print('\n=== Test 4: Create duplicate (should fail - UniqueConstraint) ===')
try:
    obs2 = StrategyReturnObservation(
        strategy_version=sv,
        backtest_result=br,
        pair=tp,
        timestamp=ts,
        period='1h',
        net_return=Decimal('0.03'),
        equity_before=Decimal('10000.00'),
        equity_after=Decimal('10030.00')
    )
    obs2.save()
    print('ERROR: Duplicate creation succeeded - should have failed!')
except IntegrityError as e:
    print(f'Duplicate correctly blocked: IntegrityError')
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')

print('\n=== Test 5: Create second observation with different timestamp (should succeed) ===')
ts2 = datetime(2024, 1, 1, 2, 0, 0)  # Different timestamp
obs3 = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp=ts2,
    period='1h',
    net_return=Decimal('0.07'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10070.00')
)
obs3.save()
print(f'Second observation created: id={obs3.id}')
total = StrategyReturnObservation.objects.count()
print(f'Total observations: {total}')

print('\n=== Test 6: Bulk update should be blocked ===')
try:
    updated = StrategyReturnObservation.objects.filter(id=obs.id).update(net_return=Decimal('0.08'))
    obs.refresh_from_db()
    print(f'Bulk update returned: {updated}')
    print(f'After bulk update, net_return: {obs.net_return}')
    if obs.net_return == Decimal('0.08'):
        print('ERROR: Bulk update succeeded - should have been blocked!')
    else:
        print('Bulk update was blocked (value unchanged)')
except Exception as e:
    print(f'Bulk update blocked: {type(e).__name__}')

print('\n=== Test 7: Create observation with different pair (should succeed) ===')
tp_count = TradingPair.objects.count()
print(f'Total trading pairs: {tp_count}')
if tp_count > 1:
    tp2 = TradingPair.objects.all()[1]
    obs4 = StrategyReturnObservation(
        strategy_version=sv,
        backtest_result=br,
        pair=tp2,
        timestamp=ts,
        period='1h',
        net_return=Decimal('0.09'),
        equity_before=Decimal('10000.00'),
        equity_after=Decimal('10090.00')
    )
    obs4.save()
    print(f'Observation for different pair created: id={obs4.id}')
    print(f'Total observations: {StrategyReturnObservation.objects.count()}')
else:
    print('Only one trading pair available, skipping different pair test')

print('\n=== Test 8: Verify UTC timestamp handling ===')
now_utc = datetime.now(timezone.utc)
obs5 = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp=now_utc,
    period='1h',
    net_return=Decimal('0.10'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10100.00')
)
obs5.save()
print(f'UTC timestamp observation created: id={obs5.id}')
print(f'timestamp stored as: {obs5.timestamp}')

print('\n=== Test 9: Create observation with naive timestamp ===')
ts3 = datetime(2024, 1, 1, 3, 0, 0)  # naive datetime
obs6 = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp=ts3,
    period='1h',
    net_return=Decimal('0.11'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10110.00')
)
obs6.save()
print(f'Naive timestamp observation created: id={obs6.id}')
print(f'timestamp stored as: {obs6.timestamp}')

print('\n=== All tests completed ===')