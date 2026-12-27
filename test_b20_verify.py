import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

from django.db import IntegrityError
from apps.strategies.models import StrategyReturnObservation, StrategyVersion, BacktestResult
from apps.exchanges.models import TradingPair
from decimal import Decimal
import hashlib, json

tp = TradingPair.objects.first()
print('TradingPair:', tp.symbol, tp.id)

# Create StrategyVersion if not exists
sv, created = StrategyVersion.objects.get_or_create(version_id='SVTEST001', defaults={'name': 'Test Strategy Version'})
print('StrategyVersion:', sv.id, sv.version_id)

# Create BacktestResult if not exists
br, created = BacktestResult.objects.get_or_create(backtest_result_id='br-test-001', defaults={'status': 'PASSED'})
print('BacktestResult:', br.id, br.status)

print('\n=== Test 1: Create observation ===')
obs = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp='2024-01-01 01:00:00',
    period='1h',
    net_return=Decimal('0.05'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10050.00')
)
obs.full_clean()
obs.save()
print(f'Created observation: {obs}')
print(f'source_hash: {obs.source_hash}')
print(f'ID: {obs.id}')

print('\n=== Test 2: Try to update (should fail - append-only) ===')
try:
    obs.net_return = Decimal('0.06')
    obs.save()
    print('ERROR: Update succeeded - should have failed!')
except Exception as e:
    print(f'Update correctly blocked: {type(e).__name__}: {e}')

print('\n=== Test 3: Try to delete (should fail - append-only) ===')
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
        timestamp='2024-01-01 01:00:00',
        period='1h',
        net_return=Decimal('0.03'),
        equity_before=Decimal('10000.00'),
        equity_after=Decimal('10030.00'),
    )
    obs2.full_clean()
    obs2.save()
    print('ERROR: Duplicate creation succeeded - should have failed!')
except IntegrityError as e:
    print(f'Duplicate correctly blocked: IntegrityError')
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')

print('\n=== Test 5: source_hash verification ===')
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
print(f'Match: {expected_hash == obs.source_hash}')

print('\n=== Test 6: Create second observation with different timestamp ===')
obs3 = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br,
    pair=tp,
    timestamp='2024-01-01 02:00:00',  # Different timestamp
    period='1h',
    net_return=Decimal('0.07'),
    equity_before=Decimal('10000.00'),
    equity_after=Decimal('10070.00')
)
obs3.full_clean()
obs3.save()
print(f'Created second observation: {obs3}')
print(f'Total observations: {StrategyReturnObservation.objects.count()}')

print('\n=== Test 7: Verify append-only enforcement on bulk update ===')
try:
    updated = StrategyReturnObservation.objects.filter(id=obs.id).update(net_return=Decimal('0.08'))
    print(f'Bulk update returned: {updated}')
    obs.refresh_from_db()
    print(f'After bulk update, net_return: {obs.net_return}')
    if obs.net_return == Decimal('0.08'):
        print('ERROR: Bulk update succeeded - should have been blocked!')
    else:
        print('Bulk update was blocked (value unchanged)')
except Exception as e:
    print(f'Bulk update blocked: {type(e).__name__}: {e}')

print('\n=== All tests completed ===')