import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

from django.db import IntegrityError
from django.db import connection
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib, json

from apps.strategies.models import StrategyReturnObservation, StrategyVersion, BacktestResult, Strategy
from apps.exchanges.models import TradingPair
from apps.strategies.observation_windows import (
    compute_series_for_strategy_pair,
    inner_join_observations,
    LOOKBACK_BARS,
    MIN_COMMON_OBSERVATIONS,
    InsufficientOverlapError,
    ZeroVarianceError,
    InvalidObservationError,
)

# Use existing Strategy (id=1, key='test-strat')
strat = Strategy.objects.get(id=1)
print('Using existing Strategy:', strat.id, strat.key, strat.name)

# Create StrategyVersion with version_number=6
sv = StrategyVersion.objects.create(version_number=6, strategy=strat)
print('Created StrategyVersion:', sv.id, sv.version_number)

tp = TradingPair.objects.first()
br = BacktestResult.objects.first()

print()
print('=== CONSTANT VERIFICATION ===')
print(f'LOOKBACK_BARS = {LOOKBACK_BARS} (expected 720)')
print(f'MIN_COMMON_OBSERVATIONS = {MIN_COMMON_OBSERVATIONS} (expected 30)')
assert LOOKBACK_BARS == 720, f'LOOKBACK_BARS should be 720, got {LOOKBACK_BARS}'
assert MIN_COMMON_OBSERVATIONS == 30, f'MIN_COMMON_OBSERVATIONS should be 30, got {MIN_COMMON_OBSERVATIONS}'
print('✅ Constants verified')

print()
print('=== TEST: inner_join_observations — exact timestamp match ===')
ts = datetime(2024, 1, 1, 1, 0, 0)
obs = inner_join_observations(sv.id, tp.id, ts, period='1h')
if obs is None:
    print('No observation found for exact timestamp (expected for new DB)')
else:
    print(f'Found observation: id={obs.id}, timestamp={obs.timestamp}')

print()
print('=== TEST: inner_join_observations — no match ===')
obs2 = inner_join_observations(sv.id, tp.id, datetime(2025, 1, 1, 1, 0, 0), period='1h')
if obs2 is None:
    print('No observation found for misaligned timestamp (expected)')
else:
    print(f'Unexpectedly found observation: id={obs2.id}')

print()
print('=== TEST: create observations for lookback testing ===')
# Create 35 observations with sequential timestamps (to test overlap counts)
created = 0
for i in range(35):
    ts_i = datetime(2024, 1, 1, i % 24, 0, 0)  # sequential hours within day 1
    obs_i = StrategyReturnObservation(
        strategy_version=sv,
        backtest_result=br,
        pair=tp,
        timestamp=ts_i,
        period='1h',
        net_return=Decimal(f'0.{i%9 + 1}'),  # 0.1 to 0.9 repeating
        equity_before=Decimal('10000.00'),
        equity_after=Decimal('10000.00') + Decimal(f'0.{i%9 + 1}') * Decimal('100.00'),
    )
    obs_i.save()
    created += 1
print(f'Created {created} observations with sequential timestamps')

print()
print('=== TEST: compute_series_for_strategy_pair — insufficient observations ===')
# Test with only 5 observations (should raise InsufficientOverlapError)
try:
    returns, count = compute_series_for_strategy_pair(sv.id, tp.id, lookback_days=0)
    print(f'ERROR: Should have raised InsufficientOverlapError, got returns={returns}, count={count}')
except InsufficientOverlapError as e:
    print(f'✅ InsufficientOverlapError raised: {str(e)[:80]}...')
except Exception as e:
    print(f'Unexpected error: {type(e).__name__}: {e}')

print()
print('=== TEST: compute_series_for_strategy_pair — with sufficient observations ===')
# Now test with 35 observations (should succeed if enough overlap)
try:
    returns, count = compute_series_for_strategy_pair(sv.id, tp.id, lookback_days=0)
    print(f'✅ compute_series_for_strategy_pair succeeded: {count} returns, first={returns[0] if returns else "None"}')
except InsufficientOverlapError as e:
    print(f'InsufficientOverlapError: {str(e)[:80]}...')
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')

print()
print('=== TEST: ZeroVarianceError — all same returns ===')
# Create observations with identical net_return
try:
    for i in range(5):
        ts_i = datetime(2024, 1, 1, i, 0, 0)
        obs_i = StrategyReturnObservation(
            strategy_version=sv,
            backtest_result=br,
            pair=tp,
            timestamp=ts_i,
            period='1h',
            net_return=Decimal('0.05'),  # identical return
            equity_before=Decimal('10000.00'),
            equity_after=Decimal('10050.00'),
        )
        obs_i.save()
    
    returns, count = compute_series_for_strategy_pair(sv.id, tp.id, lookback_days=0)
    print(f'ERROR: Should have raised ZeroVarianceError, got {count} returns')
except ZeroVarianceError as e:
    print(f'✅ ZeroVarianceError raised: {str(e)[:80]}...')
except InsufficientOverlapError as e:
    print(f'InsufficientOverlapError (overlap check first): {str(e)[:80]}...')
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')

print()
print('=== TEST: InvalidObservationError — NaN net_return ===')
try:
    obs_nan = StrategyReturnObservation(
        strategy_version=sv,
        backtest_result=br,
        pair=tp,
        timestamp=datetime(2024, 1, 1, 5, 0, 0),
        period='1h',
        net_return=Decimal('NaN'),  # NaN
        equity_before=Decimal('10000.00'),
        equity_after=Decimal('10050.00'),
    )
    obs_nan.save()
    # Now try compute_series
    try:
        returns, count = compute_series_for_strategy_pair(sv.id, tp.id, lookback_days=0)
        print(f'ERROR: Should have raised InvalidObservationError, got {count} returns')
    except InvalidObservationError as e:
        print(f'✅ InvalidObservationError raised for NaN: {str(e)[:80]}...')
    except Exception as e:
        print(f'Error during compute_series: {type(e).__name__}: {e}')
except Exception as e:
    print(f'Error creating observation: {type(e).__name__}: {e}')

print()
print('=== TEST: Different timestamps allow separate observations ===')
# Create observations with different timestamps (should succeed - unique constraint allows this)
try:
    for i in range(5):
        ts_i = datetime(2024, 1, 1, i, 0, 0)  # different hour
        obs_i = StrategyReturnObservation(
            strategy_version=sv,
            backtest_result=br,
            pair=tp,
            timestamp=ts_i,
            period='1h',
            net_return=Decimal(f'0.{i+1}'),
            equity_before=Decimal('10000.00'),
            equity_after=Decimal('10000.00') + Decimal(f'0.{i+1}') * Decimal('100.00'),
        )
        obs_i.save()
    print(f'✅ Created 5 observations with different timestamps, total: {StrategyReturnObservation.objects.count()}')
except IntegrityError as e:
    print(f'IntegrityError (unexpected): {e}')

print()
print('=== All observation window tests completed ===')