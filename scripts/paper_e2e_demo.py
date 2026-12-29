"""PAPER end-to-end demonstration (PHASE B, stage E/F).

One reproducible scenario that walks the whole PAPER contour:

    1.  allowed Portfolio (DRAFT) creation
    2.  allowed StrategyVersion selection with B1/ResearchGate/DSR evidence
    3.  allocation through PortfolioService (M1..M5)
    4.  correct application of M1..M5
    5.  historical data read (StrategyReturnObservation, 1h closed bars)
    6.  virtual equity curve
    7.  P&L, drawdown, volatility
    8.  missing / insufficient data handling (fail-closed)
    9.  refusal on DSR / ResearchGate violation
    10. zero real orders, zero execution

SAFETY
------
Runs only against a DISPOSABLE database selected with DATABASE_PATH.
The script refuses to run when DATABASE_PATH is unset or points at the
production ``db.sqlite3``.  It never touches .env, the scheduler, LIVE
trading, execution, Git or the production database.

Usage (PowerShell):

    $env:DATABASE_PATH = "paper_e2e_disposable.sqlite3"
    .venv\\Scripts\\python.exe manage.py migrate --skip-checks
    .venv\\Scripts\\python.exe scripts\\paper_e2e_demo.py
    Remove-Item paper_e2e_disposable.sqlite3*   # dispose when finished
"""

import os
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

# --- fail-closed: disposable database only ---------------------------------
_DB_PATH = (os.environ.get('DATABASE_PATH') or '').strip()
if not _DB_PATH:
    sys.exit(
        'REFUSED: DATABASE_PATH is not set. This demo only runs against a '
        'disposable database (e.g. DATABASE_PATH=paper_e2e_disposable.sqlite3).'
    )
if Path(_DB_PATH).name == 'db.sqlite3':
    sys.exit(f'REFUSED: DATABASE_PATH={_DB_PATH!r} is the production database.')

import django  # noqa: E402

django.setup()

from django.apps import apps as django_apps  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.utils import timezone  # noqa: E402

from apps.accounts.models import SystemGlobalSettings  # noqa: E402
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.strategies.dsr import TRIALS_MULTIPLICITY  # noqa: E402
from apps.strategies.gate import ResearchGate  # noqa: E402
from apps.strategies.models import (  # noqa: E402
    BacktestResult,
    Portfolio,
    PortfolioEvent,
    PortfolioMembership,
    QuantitativeGateError,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
)
from apps.strategies.portfolio_alloc import (  # noqa: E402
    InsufficientOverlapError,
)
from apps.strategies.portfolio_paper import (  # noqa: E402
    PortfolioPaperError,
    portfolio_kpis,
    portfolio_paper_snapshot,
)
from apps.strategies.portfolio_service import (  # noqa: E402
    AVAILABLE_METHODS,
    PortfolioService,
)

RESULTS = []  # (criterion, status, detail)

PAIR = None
BASE_TS = None


def check(criterion, ok, detail=''):
    status = 'PASS' if ok else 'FAIL'
    RESULTS.append((criterion, status, detail))
    print(f'  [{status}] {criterion}: {detail}')
    return ok


# --- fixtures ---------------------------------------------------------------

def make_evidence(version, score='0.9682', trials=TRIALS_MULTIPLICITY):
    return BacktestResult.objects.create(
        pair=PAIR, strategy=version.strategy.key, version=version,
        engine_version=ResearchGate.ENGINE_VERSION, status='PASSED',
        is_oos_positive=True, oos_trades=50,
        oos_max_drawdown_pct=Decimal('5'),
        oos_net_return_pct=Decimal('3'),
        deflated_sharpe=Decimal(score),
        deflated_sharpe_multiplicity=Decimal(score),
        deflated_sharpe_trials=trials, data_end=timezone.now(),
    )


def make_version(key, status='PASSED', score='0.9682',
                 trials=TRIALS_MULTIPLICITY):
    strategy = Strategy.objects.create(key=key, name=key)
    version = StrategyVersion.objects.create(
        strategy=strategy, version_number=1, config_snapshot={}, status=status,
    )
    make_evidence(version, score=score, trials=trials)
    return version


def make_observations(version, values, base_ts=None):
    backtest = version.backtest_results.first()
    base_ts = base_ts or BASE_TS
    for i, value in enumerate(values):
        StrategyReturnObservation.objects.create(
            strategy_version=version, backtest_result=backtest,
            pair=PAIR, timestamp=base_ts - timedelta(hours=39 - i),
            period='1h', net_return=value,
            equity_before=Decimal('100'), equity_after=Decimal('100'),
        )


PATTERNS = [
    [Decimal('0.020') if i % 2 == 0 else Decimal('-0.020')
     for i in range(40)],
    [[Decimal('0.020'), Decimal('0.020'), Decimal('-0.020'),
      Decimal('-0.020')][i % 4] for i in range(40)],
    [[Decimal('0.020'), Decimal('-0.020'), Decimal('-0.020'),
      Decimal('0.020')][i % 4] for i in range(40)],
]


def make_seeded_versions(prefix):
    """Three PASSED versions with P13 evidence and 40 aligned 1h
    observations: equal volatility, zero pairwise correlation."""
    versions = []
    for n, pattern in enumerate(PATTERNS):
        version = make_version(f'{prefix}_{chr(ord("a") + n)}')
        make_observations(version, pattern)
        versions.append(version)
    return versions


def make_portfolio(name, **kwargs):
    kwargs.setdefault('const_weight_max', Decimal('0.40'))
    kwargs.setdefault('min_strategies', 2)
    kwargs.setdefault('max_strategies', 6)
    return Portfolio.objects.create(name=name, **kwargs)


def execution_row_count():
    total = 0
    for model in django_apps.get_app_config('execution').get_models():
        try:
            total += model.objects.count()
        except Exception:  # noqa: BLE001 - table may not exist yet
            pass
    return total


def volatility_from_curve(curve):
    """Annualised volatility of the virtual equity curve (1h bars).

    Derived from the curve produced by PAPER-1; the PAPER engine itself
    is not modified.
    """
    equities = [point['equity'] for point in curve]
    rets = [
        equities[i] / equities[i - 1] - 1.0
        for i in range(1, len(equities))
        if equities[i - 1] > 0
    ]
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return (var ** 0.5) * (8760.0 ** 0.5) * 100.0


# --- demo -------------------------------------------------------------------

def main():
    global PAIR, BASE_TS

    print('=' * 78)
    print('PAPER END-TO-END DEMONSTRATION (disposable database)')
    print(f'DATABASE_PATH = {_DB_PATH}')
    print('=' * 78)

    execution_before = execution_row_count()
    SystemGlobalSettings.get_settings()

    user = User.objects.create_user(username='paper_e2e', password='x')
    account = ExchangeAccount.objects.create(
        user=user, name='PaperE2E', exchange_id='bybit',
        balance_usdt=Decimal('1000'), is_testnet=True,
    )
    PAIR = TradingPair.objects.create(
        symbol='PE2E/USDT:USDT', exchange=account, base_asset='PE2E',
    )
    BASE_TS = timezone.now().replace(minute=0, second=0, microsecond=0)

    # --- 1/2/3/4: allocation through PortfolioService with M1..M5 ----------
    print('\n--- 1-4. Portfolio creation, StrategyVersion gate, allocation ---')
    seeded = make_seeded_versions('e2e')
    method_portfolios = {}
    for method in AVAILABLE_METHODS:
        portfolio = make_portfolio(f'PAPER E2E {method}', owner=user)
        result = PortfolioService.allocate(
            portfolio, list(seeded), method, actor=user,
        )
        portfolio.refresh_from_db()
        method_portfolios[method] = portfolio
        weights_pct = [str(w) for w in result['weights_pct']]
        check(
            f'{method} allocation',
            PortfolioMembership.objects.filter(portfolio=portfolio).count() == 3
            and sum(result['weights_pct']) == Decimal('100.00')
            and portfolio.total_allocated_pct == Decimal('100.00'),
            f'weights_pct={weights_pct}, total={portfolio.total_allocated_pct}',
        )

    event_methods = sorted(
        PortfolioEvent.objects.filter(event_type='ALLOCATION')
        .values_list('new_value__method', flat=True)
    )
    check(
        'append-only PortfolioEvent per allocation',
        len(event_methods) == len(AVAILABLE_METHODS),
        f'events={event_methods}',
    )

    # --- 5/6/7: historical data, equity curve, P&L, drawdown, volatility ---
    print('\n--- 5-7. Historical data, equity curve, P&L, drawdown, vol ---')
    curves = {}
    for method, portfolio in method_portfolios.items():
        snapshot = portfolio_paper_snapshot(portfolio)
        metrics = snapshot['metrics']
        curve = snapshot['equity_curve']
        curves[method] = curve
        vol = volatility_from_curve(curve)
        ok = (
            len(curve) == 41
            and metrics['periods'] == 40
            and metrics['deposit'] == '10000'
            and abs(metrics['max_drawdown_pct']) > 0
            and all(point['equity'] > 0 for point in curve)
        )
        check(
            f'{method} equity curve / P&L / drawdown',
            ok,
            f'points={len(curve)}, periods={metrics["periods"]}, '
            f'pnl={metrics["total_pnl"]} ({metrics["total_pnl_pct"]}%), '
            f'maxDD={metrics["max_drawdown_pct"]}%, vol_ann={vol:.2f}%',
        )

    # A second, deliberately different portfolio proves isolation: the same
    # observation source produces a different curve when the membership set
    # differs (N must stay >= 3 because C-04 bounds max_weight at 0.40).
    iso_third = make_version('e2e_iso_c')
    make_observations(iso_third, [Decimal('0.005')] * 40)
    iso_portfolio = make_portfolio('PAPER E2E isolation', min_strategies=3,
                                   max_strategies=3, owner=user)
    PortfolioService.allocate(
        iso_portfolio, [seeded[0], seeded[1], iso_third], 'M1', actor=user,
    )
    iso_curve = portfolio_paper_snapshot(iso_portfolio)['equity_curve']
    curves['ISOLATION'] = iso_curve
    check(
        'portfolio isolation (independent equity per portfolio)',
        len({curve[-1]['equity'] for curve in curves.values()}) > 1
        and iso_curve[-1]['equity'] != curves['M1'][-1]['equity'],
        'seeded and isolation portfolios produce different equity',
    )

    memberships_before = PortfolioMembership.objects.count()
    kpis = portfolio_kpis()
    check(
        'overview KPI aggregation',
        kpis['allocated_count'] >= len(AVAILABLE_METHODS)
        and kpis['paper_errors'] == 0,
        f'kpis={kpis}',
    )

    # --- 8: missing / insufficient data ------------------------------------
    print('\n--- 8. Missing and insufficient data handling ---')
    empty = make_portfolio('PAPER E2E empty', owner=user)
    try:
        portfolio_paper_snapshot(empty)
        check('empty portfolio fails closed', False, 'no exception raised')
    except PortfolioPaperError as exc:
        check('empty portfolio fails closed', True, str(exc))

    no_data_versions = [make_version(f'e2e_nodata_{n}') for n in range(3)]
    no_data_portfolio = make_portfolio('PAPER E2E no observations', owner=user)
    PortfolioService.allocate(no_data_portfolio, no_data_versions, 'M1',
                              actor=user)
    try:
        portfolio_paper_snapshot(no_data_portfolio)
        check('missing observations fail closed', False,
              'no exception raised')
    except InsufficientOverlapError as exc:
        check('missing observations fail closed', True, str(exc))

    short_versions = []
    for n in range(3):
        version = make_version(f'e2e_short_{n}')
        make_observations(version, [Decimal('0.001')] * 10)
        short_versions.append(version)
    short_portfolio = make_portfolio('PAPER E2E insufficient overlap', owner=user)
    PortfolioService.allocate(short_portfolio, short_versions, 'M1',
                              actor=user)
    # Baseline after the legitimate allocations above: the failing snapshot
    # attempts below must not add or change a single membership row.
    memberships_baseline = PortfolioMembership.objects.count()
    try:
        portfolio_paper_snapshot(short_portfolio)
        check('insufficient overlap (<30 bars) fails closed', False,
              'no exception raised')
    except InsufficientOverlapError as exc:
        check('insufficient overlap (<30 bars) fails closed', True, str(exc))

    check(
        'failed snapshots wrote nothing',
        PortfolioMembership.objects.count() == memberships_baseline,
        f'memberships unchanged at {memberships_baseline}',
    )

    # --- 9: DSR / ResearchGate refusal -------------------------------------
    print('\n--- 9. DSR / ResearchGate refusal ---')
    low_dsr = [
        make_version('e2e_dsr_a'),
        make_version('e2e_dsr_b', score='0.90'),
        make_version('e2e_dsr_c'),
    ]
    dsr_portfolio = make_portfolio('PAPER E2E low DSR', owner=user)
    try:
        PortfolioService.allocate(dsr_portfolio, low_dsr, 'M1', actor=user)
        check('low DSR participant refused', False,
              'allocation unexpectedly succeeded')
    except QuantitativeGateError as exc:
        check('low DSR participant refused', True, str(exc))
    check(
        'refusal left no memberships/event',
        not PortfolioMembership.objects.filter(
            portfolio=dsr_portfolio).exists()
        and not PortfolioEvent.objects.filter(
            portfolio=dsr_portfolio).exists(),
        'fail-closed rollback verified',
    )

    draft_ok = False
    try:
        PortfolioService.allocate(
            make_portfolio('PAPER E2E draft', owner=user),
            [make_version('e2e_draft_x'),
             make_version('e2e_draft_y', status='DRAFT')],
            'M1', actor=user,
        )
    except QuantitativeGateError:
        draft_ok = True
    check('non-PASSED StrategyVersion refused', draft_ok,
          'DRAFT participant rejected by the status gate')

    # --- 10: no real orders / execution ------------------------------------
    print('\n--- 10. No real orders, no execution ---')
    execution_after = execution_row_count()
    check(
        'execution tables unchanged (no orders, no trades)',
        execution_before == execution_after,
        f'rows before={execution_before}, after={execution_after}',
    )
    check(
        'PAPER snapshots are read-only',
        PortfolioMembership.objects.count() == memberships_baseline,
        f'memberships still {memberships_baseline}',
    )

    # --- summary ------------------------------------------------------------
    failed = [row for row in RESULTS if row[1] == 'FAIL']
    print('\n' + '=' * 78)
    print(f'RESULT: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    for criterion, status, detail in failed:
        print(f'  FAILED: {criterion}: {detail}')
    print('=' * 78)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
