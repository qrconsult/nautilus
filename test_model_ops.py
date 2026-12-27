import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import IntegrityError
from apps.strategies.models import StrategyReturnObservation, StrategyVersion, BacktestResult
from apps.exchanges.models import TradingPair

tp = TradingPair.objects.first()
sv, _ = StrategyVersion.objects.get_or_create(version_id='SVTEST001', defaults={'name': 'Test Strategy Version'})

# Test 1: Create a new observation (should work - append-only creation)
print('=== Test 1: Create observation ===')
obs = StrategyReturnObservation(
    strategy_version=sv,
    backtest_result=br if 'br' in dir() else None,  # will fix
    pair=tp,
    timestamp='2024-01-01 01:00:00',
    period='1h',
    net_return=0.05,
    equity_before=10000.00,
    equity_after=10050.00,
)
try:
    obs.full_clean()
    obs.save()
    print(f'Created observation: {obs}')
    print(f'source_hash: {obs.source_hash}')
    print(f'ID: {obs.id}')
except Exception as e:
    print(f'Error creating: {type(e).__name__}: {e}')

# Test 2: Try to update (should fail - append-only)
print()
print('=== Test 2: Update observation (should fail) ===')
try:
    obs.net_return = 0.06
    obs.save()
    print('ERROR: Update succeeded - should have failed!')
except Exception as e:
    print(f'Update correctly blocked: {type(e).__name__}')

# Test 3: Try to delete (should fail - append-only)
print()
print('=== Test 3: Delete observation (should fail) ===')
try:
    obs.delete()
    print('ERROR: Delete succeeded - should have failed!')
except Exception as e:
    print(f'Delete correctly blocked: {type(e).__name__}')

# Test 4: Create duplicate (should fail - UniqueConstraint)
print()
print('=== Test 4: Create duplicate (should fail - UniqueConstraint) ===')
try:
    obs2 = StrategyReturnObservation(
        strategy_version=sv,
        pair=tp,
        timestamp='2024-01-01 01:00:00',
        period='1h',
        net_return=0.03,
        equity_before=10000.00,
        equity_after=10030.00,
    )
    obs2.full_clean()
    obs2.save()
    print('ERROR: Duplicate creation succeeded - should have failed!')
except IntegrityError as e:
    print(f'Duplicate correctly blocked: IntegrityError')
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')

# Test 5: Verify source_hash computation
print()
print('=== Test 5: source_hash verification ===')
import hashlib, json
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