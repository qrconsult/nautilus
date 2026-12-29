from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data import derivatives_writer, funding_writer
from apps.market_data.models import CarrySnapshot, DerivativesMetric, FundingHistory
from apps.strategies.carry_execution import CarryEngine, CarryError
from apps.strategies.carry_radar import CarryRadarService
from apps.strategies.gate import GateDecision
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import (
    BacktestResult, CarryFundingPayment, CarryPosition, LabJob, PathConfig,
)


def _utc_grid_anchor(ref_dt):
    utc = ref_dt.astimezone(dt_timezone.utc) if getattr(ref_dt, 'tzinfo', None) else ref_dt.replace(tzinfo=dt_timezone.utc)
    return utc.replace(hour=(utc.hour // 8) * 8, minute=0, second=0, microsecond=0)


def _seed_funding_series(pair, anchor_utc, days=10, rate=Decimal('0.0002'), interval_hours=8, eval_time=None):
    ev = eval_time or anchor_utc
    for i in range(31):
        ts = anchor_utc - timedelta(days=days) + timedelta(hours=interval_hours * i)
        out = funding_writer.write_funding_rate(
            pair=pair,
            event_timestamp=ts,
            collection_timestamp=ev,
            rate=rate,
            interval_hours=interval_hours,
            source_exchange=pair.exchange.exchange_id,
            schema_ingestion_version='funding-contract-v1',
            evaluation_time=ev,
        )
        assert out.accepted, out


def _seed_metric_snapshot(pair, ts_utc, *, funding_rate=Decimal('0.0002'),
                          mark_price=Decimal('100.2'), spot_price=Decimal('100'),
                          eval_time=None):
    ev = eval_time or ts_utc
    out = derivatives_writer.write_derivatives_snapshot(
        pair=pair,
        event_timestamp=ts_utc,
        collection_timestamp=ev,
        evaluation_time=ev,
        funding_status='OK',
        oi_status='OK',
        mark_status='OK',
        spot_status='OK',
        funding_rate=funding_rate,
        open_interest=Decimal('1000'),
        open_interest_usd=Decimal('100000'),
        mark_price=mark_price,
        spot_price=spot_price,
        next_funding_time=ts_utc + timedelta(hours=8),
        source_exchange=pair.exchange.exchange_id,
        schema_ingestion_version='deriv-snapshot-contract-v1',
    )
    assert out.accepted, out
    return DerivativesMetric.objects.get(pk=out.metric_id)


class CarryExecutionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='carry-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Carry Paper', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            quote_asset='USDT', min_notional=Decimal('5'),
            max_leverage=10, is_active=True,
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.carry_execution_enabled = True
        self.settings.carry_min_net_apr_pct = Decimal('5')
        self.settings.strategy_mode = 'CARRY_ONLY'
        self.settings.execution_mode = 'YOLO'
        self.settings.save()
        PathConfig.ensure_defaults()

        self.now = _utc_grid_anchor(timezone.now())
        _seed_funding_series(self.pair, self.now, rate=Decimal('0.0002'), eval_time=self.now)
        self.metric = _seed_metric_snapshot(
            self.pair, self.now,
            funding_rate=Decimal('0.0002'),
            mark_price=Decimal('100.2'),
            spot_price=Decimal('100'),
            eval_time=self.now,
        )

    def _open(self, **kwargs):
        return CarryEngine.open_paper(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, **kwargs,
        )

    def test_open_paper_creates_delta_neutral_pair(self):
        pos = self._open()

        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(pos.mode, 'PAPER')
        self.assertEqual(pos.spot_symbol, 'BTC/USDT')
        self.assertEqual(pos.perp_symbol, 'BTC/USDT:USDT')
        self.assertEqual(pos.spot_qty, pos.perp_qty)
        self.assertGreater(pos.spot_qty, 0)
        self.assertGreater(pos.entry_basis_pct, 0)
        self.assertLessEqual(pos.entry_basis_pct, Decimal('0.50'))
        self.assertGreater(pos.entry_fees, 0)
        self.assertEqual(pos.funding_received, 0)

    def test_open_rejects_missing_spot_price(self):
        self.metric.spot_price = None
        self.metric.spot_status = 'MISSING'
        self.metric.status = 'PARTIAL'
        self.metric.save(update_fields=['spot_price', 'spot_status', 'status'])

        with self.assertRaises(CarryError):
            self._open()

    def test_open_rejects_basis_above_limit(self):
        self.metric.mark_price = Decimal('101')
        self.metric.save(update_fields=['mark_price'])

        with self.assertRaises(CarryError):
            self._open()

    def test_open_rejects_negative_current_funding(self):
        self.metric.funding_rate = Decimal('-0.0001')
        self.metric.save(update_fields=['funding_rate'])

        with self.assertRaises(CarryError):
            self._open()

    def test_open_rejects_live_mode(self):
        with self.assertRaises(CarryError):
            CarryEngine.open(
                self.account, self.pair, capital_pct=Decimal('10'),
                mode='LIVE', now=self.now,
            )

    def test_duplicate_open_is_rejected(self):
        self._open()
        with self.assertRaises(CarryError):
            self._open()

    def test_mark_to_market_uses_both_legs_and_fees(self):
        pos = self._open()
        entry_fees = pos.entry_fees

        updates = CarryEngine.update_pair(
            self.account, self.pair,
            spot_price=Decimal('100'), perp_price=Decimal('100.1'),
            funding_rate=Decimal('0.0002'), now=self.now + timedelta(hours=1),
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')
        self.assertLess(pos.current_basis_pct, pos.entry_basis_pct)
        self.assertGreater(pos.unrealized_pnl, -entry_fees)
        self.assertTrue(updates)

    def test_negative_funding_closes_both_legs(self):
        pos = self._open()

        CarryEngine.update_pair(
            self.account, self.pair,
            spot_price=Decimal('100'), perp_price=Decimal('100.2'),
            funding_rate=Decimal('-0.0001'), now=self.now + timedelta(hours=1),
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertIn('funding', pos.close_reason.lower())
        self.assertEqual(pos.unrealized_pnl, 0)
        self.assertIsNotNone(pos.closed_at)
        self.assertGreater(pos.spot_exit_price, 0)
        self.assertGreater(pos.perp_exit_price, 0)

    def test_basis_spike_closes_both_legs(self):
        pos = self._open()

        CarryEngine.update_pair(
            self.account, self.pair,
            spot_price=Decimal('100'), perp_price=Decimal('101'),
            funding_rate=Decimal('0.0002'), now=self.now + timedelta(hours=1),
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertIn('basis', pos.close_reason.lower())

    def test_funding_payment_is_accrued_once(self):
        pos = self._open()
        settlement = self.now + timedelta(hours=8)
        ev_time = settlement + timedelta(minutes=5)
        out = funding_writer.write_funding_rate(
            pair=self.pair,
            event_timestamp=settlement,
            collection_timestamp=ev_time,
            rate=Decimal('0.0002'),
            interval_hours=8,
            source_exchange=self.account.exchange_id,
            schema_ingestion_version='funding-contract-v1',
            evaluation_time=ev_time,
        )
        self.assertTrue(out.accepted, out)

        CarryEngine.update_pair(
            self.account, self.pair,
            spot_price=Decimal('100'), perp_price=Decimal('100.2'),
            funding_rate=Decimal('0.0002'), now=settlement + timedelta(minutes=5),
        )
        CarryEngine.update_pair(
            self.account, self.pair,
            spot_price=Decimal('100'), perp_price=Decimal('100.2'),
            funding_rate=Decimal('0.0002'), now=settlement + timedelta(minutes=10),
        )

        pos.refresh_from_db()
        self.assertEqual(CarryFundingPayment.objects.filter(carry_position=pos).count(), 1)
        self.assertGreater(pos.funding_received, 0)
        payment = CarryFundingPayment.objects.get(carry_position=pos)
        self.assertEqual(payment.amount, pos.funding_received)

    def test_close_all_closes_paper_positions(self):
        pos = self._open()

        result = CarryEngine.close_all(
            self.account, reason='KILL SWITCH',
            prices={self.pair.symbol: (Decimal('100'), Decimal('100.2'))},
            now=self.now + timedelta(hours=2),
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(result['closed'], 1)
        self.assertEqual(result['errors'], [])

    def test_manage_account_does_not_exceed_existing_path_budget(self):
        self._open()
        other = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.account, base_asset='ETH',
            quote_asset='USDT', min_notional=Decimal('5'), max_leverage=10,
            is_active=True,
        )
        _seed_metric_snapshot(
            other, self.now,
            funding_rate=Decimal('0.0002'),
            mark_price=Decimal('200'),
            spot_price=Decimal('200'),
            eval_time=self.now,
        )
        _seed_funding_series(other, self.now, rate=Decimal('0.0002'), eval_time=self.now)

        report = CarryEngine.manage_account(
            self.account, allow_open=True, capital_pct=Decimal('10'),
            now=self.now,
        )

        self.assertEqual(CarryPosition.objects.filter(account=self.account).count(), 1)
        self.assertEqual(report['opened'], 0)

    def test_manage_account_opens_only_eligible_pair(self):
        other = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.account, base_asset='ETH',
            quote_asset='USDT', min_notional=Decimal('5'), max_leverage=10,
            is_active=True,
        )
        _seed_metric_snapshot(
            other, self.now,
            funding_rate=Decimal('0.0001'),
            mark_price=Decimal('200'),
            spot_price=Decimal('200'),
            eval_time=self.now,
        )
        _seed_funding_series(other, self.now, rate=Decimal('0.0001'), eval_time=self.now)

        report = CarryEngine.manage_account(
            self.account, allow_open=True, capital_pct=Decimal('20'),
            now=self.now,
        )

        self.assertEqual(CarryPosition.objects.filter(account=self.account).count(), 1)
        self.assertEqual(report['opened'], 1)
        self.assertEqual(report['errors'], [])


class _FakeLiveCarryGateway:
    """Управляемый фейк ExchangeGateway для сценарных тестов Carry LIVE."""

    def __init__(
        self,
        spot_price=Decimal('100'),
        perp_price=Decimal('100.2'),
        balance_usdt=Decimal('1000'),
        spot_fee=Decimal('0.0002'),
        spot_fee_currency='BTC',
        perp_fail=False,
        unwind_fail=False,
        close_spot_fail=False,
        perp_position=None,
        spot_balance=None,
    ):
        self.spot_price = spot_price
        self.perp_price = perp_price
        self.balance_usdt = balance_usdt
        self.spot_fee = spot_fee
        self.spot_fee_currency = spot_fee_currency
        self.perp_fail = perp_fail
        self.unwind_fail = unwind_fail
        self.close_spot_fail = close_spot_fail
        self.perp_position = perp_position
        self.spot_balance = spot_balance
        self.calls = []

    def fetch_spot_price(self, spot_symbol):
        self.calls.append(('fetch_spot_price', spot_symbol))
        return self.spot_price

    def fetch_price(self, symbol):
        self.calls.append(('fetch_price', symbol))
        return self.perp_price

    def fetch_balance_usdt(self):
        return self.balance_usdt

    def set_leverage(self, symbol, leverage):
        self.calls.append(('set_leverage', symbol, leverage))
        return True

    def amount_to_precision(self, symbol, amount):
        return Decimal(str(amount)).quantize(Decimal('0.0001'))

    def spot_amount_to_precision(self, spot_symbol, amount):
        return Decimal(str(amount)).quantize(Decimal('0.0001'))

    def align_carry_quantity(self, spot_symbol, perp_symbol, raw_qty):
        return Decimal(str(raw_qty)).quantize(Decimal('0.0001'))

    def open_spot_market_buy(self, spot_symbol, amount, price_hint=None, client_order_id=None):
        self.calls.append(('open_spot_market_buy', spot_symbol, amount))
        return {
            'id': 'spot-buy-1',
            'price': self.spot_price,
            'filled': Decimal(str(amount)),
            'fee': self.spot_fee,
            'fee_currency': self.spot_fee_currency,
            'raw': {},
        }

    def open_market_order(self, symbol, position_side, amount, client_order_id=None):
        from apps.execution.exchange_gateway import ExchangeGatewayError
        self.calls.append(('open_market_order', symbol, position_side, amount))
        if self.perp_fail:
            raise ExchangeGatewayError("Simulated perp rejection")
        return {
            'id': 'perp-short-1',
            'price': self.perp_price,
            'filled': Decimal(str(amount)),
            'fee': Decimal('0.02'),
            'fee_currency': 'USDT',
            'raw': {},
        }

    def close_market_order(self, symbol, position_side, amount, client_order_id=None):
        self.calls.append(('close_market_order', symbol, position_side, amount))
        return {
            'id': 'perp-close-1',
            'price': self.perp_price,
            'filled': Decimal(str(amount)),
            'fee': Decimal('0.02'),
            'fee_currency': 'USDT',
            'raw': {},
        }

    def close_spot_market_sell(self, spot_symbol, amount, client_order_id=None):
        from apps.execution.exchange_gateway import ExchangeGatewayError
        self.calls.append(('close_spot_market_sell', spot_symbol, amount))
        if self.unwind_fail or self.close_spot_fail:
            raise ExchangeGatewayError("Simulated spot sell rejection")
        return {
            'id': 'spot-sell-1',
            'price': self.spot_price,
            'filled': Decimal(str(amount)),
            'fee': Decimal('0.02'),
            'fee_currency': 'USDT',
            'raw': {},
        }

    def fetch_spot_asset_balance(self, asset):
        return self.spot_balance

    def get_perp_position(self, symbol):
        return self.perp_position


class CarryLiveExecutionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='carry-live', password='x', is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Carry Live Testnet', exchange_id='bybit',
            api_key='k', api_secret='s',
            balance_usdt=Decimal('1000'), is_testnet=True,
            research_only=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            quote_asset='USDT', min_notional=Decimal('5'),
            max_leverage=10, is_active=True,
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.carry_execution_enabled = True
        self.settings.carry_min_net_apr_pct = Decimal('5')
        self.settings.allow_live_trading = True
        self.settings.strategy_mode = 'CARRY_ONLY'
        self.settings.save()
        PathConfig.ensure_defaults()
        PathConfig.objects.filter(path='CARRY').update(live_ready=True)

        # Owner profile in LIVE mode (required by the new fail-closed gate).
        UserTradingProfile.objects.create(user=self.user, trading_mode='LIVE')

        # ResearchGate allowed by default for positive LIVE tests. Denial
        # tests override this with a nested patch.
        gate_patcher = patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: ResearchGate allowed'),
        )
        gate_patcher.start()
        self.addCleanup(gate_patcher.stop)

        self.now = _utc_grid_anchor(timezone.now())
        _seed_funding_series(self.pair, self.now, rate=Decimal('0.0002'), eval_time=self.now)
        _seed_metric_snapshot(
            self.pair, self.now,
            funding_rate=Decimal('0.0002'),
            mark_price=Decimal('100.2'),
            spot_price=Decimal('100'),
            eval_time=self.now,
        )

    def test_open_live_executes_both_legs_and_aligns_base_fee(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.0005'), spot_fee_currency='BTC')
        pos = CarryEngine.open(
            self.account, self.pair, capital_pct=Decimal('10'),
            mode='LIVE', now=self.now, gateway=gw,
        )

        self.assertEqual(pos.mode, 'LIVE')
        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(pos.spot_entry_order_id, 'spot-buy-1')
        self.assertEqual(pos.perp_entry_order_id, 'perp-short-1')
        self.assertEqual(pos.spot_qty, pos.perp_qty)
        self.assertGreater(pos.entry_fees, 0)
        call_names = [c[0] for c in gw.calls]
        self.assertIn('set_leverage', call_names)
        self.assertLess(call_names.index('open_spot_market_buy'), call_names.index('open_market_order'))

    def test_open_live_unwinds_spot_when_perp_fails(self):
        gw = _FakeLiveCarryGateway(perp_fail=True, unwind_fail=False)
        with self.assertRaises(CarryError) as ctx:
            CarryEngine.open_live(
                self.account, self.pair, capital_pct=Decimal('10'),
                now=self.now, gateway=gw,
            )

        self.assertIn('unwind ok', str(ctx.exception).lower())
        self.assertEqual(CarryPosition.objects.count(), 0)
        self.assertIn('close_spot_market_sell', [c[0] for c in gw.calls])

    def test_open_live_persists_unhedged_when_unwind_also_fails(self):
        from apps.execution.models import ReconciliationEvent
        gw = _FakeLiveCarryGateway(perp_fail=True, unwind_fail=True)
        with self.assertRaises(CarryError):
            CarryEngine.open_live(
                self.account, self.pair, capital_pct=Decimal('10'),
                now=self.now, gateway=gw,
            )

        pos = CarryPosition.objects.get()
        self.assertEqual(pos.status, 'UNHEDGED')
        self.assertEqual(pos.perp_qty, Decimal('0'))
        self.assertGreater(pos.spot_qty, Decimal('0'))
        self.assertEqual(pos.spot_entry_order_id, 'spot-buy-1')
        self.assertEqual(
            ReconciliationEvent.objects.filter(account=self.account, severity='CRITICAL').count(), 1,
        )

    def test_close_live_closes_perp_first_then_spot(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.02'), spot_fee_currency='USDT')
        pos = CarryEngine.open_live(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, gateway=gw,
        )
        gw.spot_balance = {'free': pos.spot_qty, 'total': pos.spot_qty}
        gw.calls.clear()

        CarryEngine.close_position(pos, reason='manual', now=self.now + timedelta(hours=1), gateway=gw)

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.perp_exit_order_id, 'perp-close-1')
        self.assertEqual(pos.spot_exit_order_id, 'spot-sell-1')
        self.assertEqual(pos.reconciliation_note, 'CLOSED_BOTH_LEGS')
        call_names = [c[0] for c in gw.calls]
        self.assertLess(call_names.index('close_market_order'), call_names.index('close_spot_market_sell'))

    def test_close_live_marks_unhedged_if_spot_sell_fails_after_perp_close(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.02'), spot_fee_currency='USDT')
        pos = CarryEngine.open_live(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, gateway=gw,
        )
        gw.spot_balance = {'free': pos.spot_qty, 'total': pos.spot_qty}
        gw.close_spot_fail = True

        with self.assertRaises(CarryError):
            CarryEngine.close_position(pos, reason='KILL SWITCH', now=self.now + timedelta(hours=1), gateway=gw)

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'UNHEDGED')
        self.assertEqual(pos.perp_exit_order_id, 'perp-close-1')
        self.assertEqual(pos.spot_exit_order_id, '')

    def test_reconcile_live_verifies_matching_legs(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.02'), spot_fee_currency='USDT')
        pos = CarryEngine.open_live(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, gateway=gw,
        )
        gw.perp_position = {'contracts': pos.perp_qty, 'side': 'SHORT', 'raw': {}}
        gw.spot_balance = {'free': pos.spot_qty, 'total': pos.spot_qty}

        report = CarryEngine.reconcile_live_positions(self.account, now=self.now, gateway=gw)

        pos.refresh_from_db()
        self.assertEqual(report['verified'], 1)
        self.assertEqual(report['unhedged'], [])
        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(pos.reconciliation_note, 'OK')

    def test_reconcile_live_detects_missing_perp_leg_as_unhedged(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.02'), spot_fee_currency='USDT')
        pos = CarryEngine.open_live(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, gateway=gw,
        )
        gw.perp_position = {}  # Биржа подтвердила: perp-позиции нет (ADL/ликвидация)
        gw.spot_balance = {'free': pos.spot_qty, 'total': pos.spot_qty}

        report = CarryEngine.reconcile_live_positions(self.account, now=self.now, gateway=gw)

        pos.refresh_from_db()
        self.assertEqual(report['verified'], 0)
        self.assertEqual(len(report['unhedged']), 1)
        self.assertEqual(pos.status, 'UNHEDGED')

    def test_reconcile_live_fail_closed_when_api_unavailable(self):
        gw = _FakeLiveCarryGateway(spot_fee=Decimal('0.02'), spot_fee_currency='USDT')
        pos = CarryEngine.open_live(
            self.account, self.pair, capital_pct=Decimal('10'),
            now=self.now, gateway=gw,
        )
        gw.perp_position = None  # API временно недоступен
        gw.spot_balance = {'free': pos.spot_qty, 'total': pos.spot_qty}

        report = CarryEngine.reconcile_live_positions(self.account, now=self.now, gateway=gw)

        pos.refresh_from_db()
        self.assertEqual(report['verified'], 0)
        self.assertEqual(len(report['skipped']), 1)
        self.assertEqual(pos.status, 'OPEN')


class CarryLiveAuthorizationGateTests(TestCase):
    """Regression tests for the fail-closed LIVE authorization gate in CarryEngine.

    Each test proves that a denied LIVE request is rejected BEFORE any gateway
    construction, network call, or order placement. A fake gateway records calls
    so we can assert zero exchange interaction on denial.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            username='carry-gate', password='x', is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Carry Gate Testnet', exchange_id='bybit',
            api_key='k', api_secret='s',
            balance_usdt=Decimal('1000'), is_testnet=True,
            research_only=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            quote_asset='USDT', min_notional=Decimal('5'),
            max_leverage=10, is_active=True,
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.carry_execution_enabled = True
        self.settings.carry_min_net_apr_pct = Decimal('5')
        self.settings.allow_live_trading = True
        self.settings.strategy_mode = 'CARRY_ONLY'
        self.settings.save()
        PathConfig.ensure_defaults()
        PathConfig.objects.filter(path='CARRY').update(live_ready=True)

        # Owner profile in LIVE mode + staff (can_switch_trading_mode=True).
        UserTradingProfile.objects.create(user=self.user, trading_mode='LIVE')

        self.now = _utc_grid_anchor(timezone.now())
        _seed_funding_series(self.pair, self.now, rate=Decimal('0.0002'), eval_time=self.now)
        _seed_metric_snapshot(
            self.pair, self.now,
            funding_rate=Decimal('0.0002'),
            mark_price=Decimal('100.2'),
            spot_price=Decimal('100'),
            eval_time=self.now,
        )

    def _fake_gw(self):
        return _FakeLiveCarryGateway(spot_fee=Decimal('0.0005'), spot_fee_currency='BTC')

    def _assert_rejected_before_gateway(self, gw, exc_ctx):
        """Assert CarryError was raised and the fake gateway saw zero calls."""
        self.assertIsNotNone(exc_ctx)
        self.assertEqual(gw.calls, [], f"Gateway was called on denial: {gw.calls}")
        self.assertEqual(CarryPosition.objects.count(), 0)

    def test_open_live_rejected_when_allow_live_trading_false(self):
        """LIVE is rejected when the global allow_live_trading flag is False,
        even with carry flags/API keys/PathConfig all enabled."""
        self.settings.allow_live_trading = False
        self.settings.save()
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('allow_live_trading', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_mode_live_rejected_when_allow_live_trading_false(self):
        """CarryEngine.open(mode='LIVE') dispatches to the same gate."""
        self.settings.allow_live_trading = False
        self.settings.save()
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    mode='LIVE', now=self.now, gateway=gw,
                )
        self.assertIn('allow_live_trading', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_owner_profile_missing(self):
        """LIVE is rejected when the account owner has no trading profile."""
        UserTradingProfile.objects.filter(user=self.user).delete()
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('профиль', str(ctx.exception).lower())
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_account_has_no_owner(self):
        """LIVE is rejected when the account has user=NULL (legacy/shared)."""
        self.account.user = None
        self.account.save(update_fields=['user'])
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('владельца', str(ctx.exception).lower())
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_profile_is_paper(self):
        """LIVE is rejected when the owner profile is in PAPER mode."""
        profile = UserTradingProfile.objects.get(user=self.user)
        profile.trading_mode = 'PAPER'
        profile.save(update_fields=['trading_mode'])
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('LIVE', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_can_switch_trading_mode_fails(self):
        """LIVE is rejected when can_switch_trading_mode(owner) is False.
        A non-staff user in a non-SINGLE_ADMIN_MODE environment fails."""
        self.user.is_staff = False
        self.user.save(update_fields=['is_staff'])
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('can_switch_trading_mode', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_research_only(self):
        """LIVE is rejected when the account is marked research_only."""
        self.account.research_only = True
        self.account.save(update_fields=['research_only'])
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('research_only', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_inactive_account(self):
        """LIVE is rejected when the account is inactive."""
        self.account.is_active = False
        self.account.save(update_fields=['is_active'])
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('неактивен', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_research_gate_denies(self):
        """LIVE is rejected when ResearchGate denies the request."""
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(False, 'test: ResearchGate denied'),
        ):
            with self.assertRaises(CarryError) as ctx:
                CarryEngine.open_live(
                    self.account, self.pair, capital_pct=Decimal('10'),
                    now=self.now, gateway=gw,
                )
        self.assertIn('ResearchGate', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_research_gate_has_no_result(self):
        """LIVE fails closed when no backtest result exists for the Carry
        evidence key ('carry_radar'). Without a mock, ResearchGate.evaluate
        runs for real and finds no BacktestResult."""
        gw = self._fake_gw()
        # No patch: ResearchGate.evaluate runs for real and finds no BacktestResult.
        with self.assertRaises(CarryError) as ctx:
            CarryEngine.open_live(
                self.account, self.pair, capital_pct=Decimal('10'),
                now=self.now, gateway=gw,
            )
        self.assertIn('ResearchGate', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_rejected_when_only_directional_backtest_exists(self):
        """Regression: a 'funding_squeeze' (directional) BacktestResult must NOT
        authorize Carry LIVE. CARRY_ONLY is non-directional; only a dedicated
        'carry_radar' backtest key can authorize it. A positive directional
        backtest is not a Carry approval."""
        # Create a positive, passing funding_squeeze backtest result.
        BacktestResult.objects.create(
            pair=self.pair,
            strategy='funding_squeeze',
            status='PASSED',
            oos_net_return_pct=Decimal('10.0'),
            oos_max_drawdown_pct=Decimal('5.0'),
            oos_trades=50,
            data_end=self.now,
            engine_version='wf-v1',
            is_oos_positive=True,
            approved_for_live=True,
        )
        gw = self._fake_gw()
        # No patch: ResearchGate.evaluate runs for real. It looks for
        # strategy='carry_radar' and finds nothing, so it fails closed.
        with self.assertRaises(CarryError) as ctx:
            CarryEngine.open_live(
                self.account, self.pair, capital_pct=Decimal('10'),
                now=self.now, gateway=gw,
            )
        self.assertIn('ResearchGate', str(ctx.exception))
        self._assert_rejected_before_gateway(gw, ctx)

    def test_open_live_allowed_when_all_gates_pass(self):
        """Positive test: all gates explicitly configured, LIVE opens successfully.
        Verifies ResearchGate is called with the dedicated 'carry_radar' key."""
        gw = self._fake_gw()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: ResearchGate allowed'),
        ) as mock_eval:
            pos = CarryEngine.open_live(
                self.account, self.pair, capital_pct=Decimal('10'),
                now=self.now, gateway=gw,
            )
        self.assertEqual(pos.mode, 'LIVE')
        self.assertEqual(pos.status, 'OPEN')
        self.assertGreater(len(gw.calls), 0)
        # Verify the dedicated Carry evidence key was used, not a directional mapping.
        mock_eval.assert_called_once()
        call_kwargs = mock_eval.call_args
        self.assertEqual(call_kwargs.kwargs.get('strategy'), 'carry_radar')

    def test_run_carry_cli_cannot_bypass_live_gate(self):
        """The run_carry CLI path cannot open LIVE through the bypass.
        Denied requests produce no orders/positions."""
        self.settings.allow_live_trading = False
        self.settings.save()
        with patch(
            'apps.strategies.gate.ResearchGate.evaluate',
            return_value=GateDecision(True, 'test: allowed'),
        ):
            with self.assertRaises(CommandError):
                call_command(
                    'run_carry',
                    '--account', str(self.account.id),
                    '--action', 'open',
                    '--mode', 'live',
                    '--pair', 'BTC/USDT:USDT',
                )
        self.assertEqual(CarryPosition.objects.count(), 0)

    def test_paper_mode_unchanged_by_gate(self):
        """PAPER mode is unaffected by the LIVE authorization gate."""
        self.settings.allow_live_trading = False
        self.settings.save()
        # PAPER should still work even with allow_live_trading=False.
        pos = CarryEngine.open_paper(
            self.account, self.pair, capital_pct=Decimal('10'), now=self.now,
        )
        self.assertEqual(pos.mode, 'PAPER')
        self.assertEqual(pos.status, 'OPEN')


class CarryRadarTests(TestCase):
    """Carry Radar читает CarryEngine и не пишет снимки на GET."""

    def setUp(self):
        self.user = User.objects.create_user(username='carry-radar-user', password='x')
        self.client.force_login(self.user)
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Carry Radar Paper', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            quote_asset='USDT', min_notional=Decimal('5'),
            max_leverage=10, is_active=True,
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.carry_execution_enabled = False
        self.settings.carry_min_net_apr_pct = Decimal('5')
        self.settings.carry_max_positions = 2
        self.settings.save()
        PathConfig.ensure_defaults()

        now_live = timezone.now().astimezone(dt_timezone.utc).replace(second=0, microsecond=0)
        self.now = _utc_grid_anchor(now_live)
        _seed_funding_series(self.pair, self.now, rate=Decimal('0.0002'), eval_time=now_live)
        self.metric = _seed_metric_snapshot(
            self.pair, now_live,
            funding_rate=Decimal('0.0002'),
            mark_price=Decimal('100.2'),
            spot_price=Decimal('100'),
            eval_time=now_live,
        )

    def test_carry_page_does_not_write_snapshots_on_get_and_status_matches_engine(self):
        before = CarrySnapshot.objects.count()
        resp = self.client.get(f'/carry/?account_id={self.account.id}')

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any(r['display_status'] == 'CANDIDATE' for r in resp.context['rows']))
        self.assertEqual(CarrySnapshot.objects.count(), before)
        self.assertContains(resp, 'basis')

    def _synthetic_carry_rows(self):
        base = {
            'funding_rate': 0.0001,
            'funding_30d_apr_pct': 10.0,
            'net_apr_pct': 8.0,
            'basis_pct': 0.1,
            'price_age_minutes': 1.0,
            'capital_split_pct': 50.0,
            'basis_limit_pct': 0.5,
            'threshold_source': 'test-settings',
            'trade_mode': 'PAPER',
        }
        return [
            dict(base, pair='AAA/USDT:USDT', display_status='READY', reasons=[]),
            dict(base, pair='BBB/USDT:USDT', display_status='CANDIDATE', reasons=['reason b']),
            dict(base, pair='CCC/USDT:USDT', display_status='CANDIDATE', reasons=['reason c']),
        ]

    @patch('apps.execution.views.CARRY_PAGE_SIZE', new=2)
    def test_carry_server_pagination_filters_and_params_preserved(self):
        rows = self._synthetic_carry_rows()
        with patch('apps.execution.views.CarryRadarService.rows', return_value=rows):
            page1 = self.client.get(f'/carry/?account_id={self.account.id}')
            self.assertEqual(page1.status_code, 200)
            self.assertEqual(page1.context['rows_total'], 3)
            self.assertEqual(page1.context['rows_filtered_total'], 3)
            self.assertEqual(page1.context['carry_pages'], 2)
            self.assertEqual(page1.context['carry_page'], 1)
            self.assertEqual(len(page1.context['rows']), 2)
            self.assertEqual(page1.context['actionable_count'], 1)
            self.assertEqual(page1.context['candidate_count'], 2)
            html1 = page1.content.decode('utf-8')
            self.assertIn('Показано 1–2 из 3', html1)
            self.assertIn('Страница 1 из 2', html1)
            self.assertIn('carry_page=2', html1)

            page2 = self.client.get(f'/carry/?account_id={self.account.id}&carry_page=2')
            self.assertEqual(page2.status_code, 200)
            self.assertEqual(page2.context['carry_page'], 2)
            self.assertEqual(len(page2.context['rows']), 1)
            pairs = [r['pair'] for r in page1.context['rows'] + page2.context['rows']]
            self.assertEqual(sorted(pairs), ['AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT'])
            self.assertEqual(len(pairs), len(set(pairs)))

            clamped = self.client.get(f'/carry/?account_id={self.account.id}&carry_page=999')
            self.assertEqual(clamped.context['carry_page'], 2)
            invalid = self.client.get(f'/carry/?account_id={self.account.id}&carry_page=bad')
            self.assertEqual(invalid.context['carry_page'], 1)

            ready = self.client.get(
                f'/carry/?account_id={self.account.id}&carry_status=READY&carry_page=1'
            )
            self.assertEqual(ready.context['carry_status'], 'READY')
            self.assertEqual(ready.context['rows_filtered_total'], 1)
            self.assertEqual(ready.context['rows_total'], 3)
            self.assertEqual(ready.context['actionable_count'], 1)
            self.assertEqual(ready.context['candidate_count'], 2)

            candidate = self.client.get(
                f'/carry/?account_id={self.account.id}&carry_status=CANDIDATE&carry_page=1'
            )
            self.assertEqual(candidate.context['rows_filtered_total'], 2)
            self.assertIn('carry_status=CANDIDATE', candidate.content.decode('utf-8'))

            found = self.client.get(
                f'/carry/?account_id={self.account.id}&carry_status=CANDIDATE&carry_q=BBB'
            )
            self.assertEqual(found.context['rows_filtered_total'], 1)
            self.assertEqual(found.context['rows'][0]['pair'], 'BBB/USDT:USDT')

            empty = self.client.get(
                f'/carry/?account_id={self.account.id}&carry_q=NO_SUCH_PAIR'
            )
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.context['rows_filtered_total'], 0)
            self.assertEqual(empty.context['rows'], [])
            html_empty = empty.content.decode('utf-8')
            self.assertIn('Нет пар под выбранный фильтр.', html_empty)
            self.assertIn('id="carryFilters"', html_empty)
            self.assertNotIn('id="carryPager"', html_empty)

    def test_radar_status_requires_engine_and_execution_preconditions(self):
        self.settings.carry_execution_enabled = True
        self.settings.save()

        rows = CarryRadarService.rows(self.account, self.settings)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row['is_actionable'])
        self.assertEqual(row['display_status'], 'READY')
        self.assertEqual(row['reasons'], [])
        self.assertIn('basis_pct', row)
        self.assertIn('price_age_minutes', row)
        self.assertIn('capital_split_pct', row)

        live_rows = CarryRadarService.rows(self.account, self.settings, trade_mode='LIVE')
        self.assertEqual(live_rows[0]['display_status'], 'CANDIDATE')
        self.assertTrue(any('live_ready' in reason for reason in live_rows[0]['reasons']))

        self.settings.carry_max_positions = 0
        self.settings.save()
        limited = CarryRadarService.rows(self.account, self.settings)[0]
        self.assertEqual(limited['display_status'], 'CANDIDATE')
        self.assertTrue(any('Лимит carry-позиций' in reason for reason in limited['reasons']))

    def test_carry_refresh_enqueues_scan_job_and_redirects_with_job_id(self):
        resp = self.client.post(
            f'/carry/?account_id={self.account.id}',
            {'action': 'refresh_carry', 'account_id': self.account.id},
        )

        self.assertEqual(resp.status_code, 302)
        self.assertIn('job_id=', resp['Location'])
        job = LabJob.objects.filter(kind='carry_scan').get()
        self.assertEqual(job.account_id, self.account.id)
        self.assertEqual(job.created_by_id, self.user.id)

    def test_carry_scan_executor_refreshes_snapshots_and_reports_counts(self):
        self.assertEqual(CarrySnapshot.objects.count(), 0)

        job, reused = LabJobManager.enqueue_or_reuse(
            kind='carry_scan', account=self.account, params={},
            user_id=self.user.id, run_sync=True,
        )

        self.assertFalse(reused)
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')
        self.assertTrue(job.result_json['ok'])
        self.assertEqual(job.result_json['rows'], 1)
        self.assertEqual(job.result_json['actionable'], 1)
        self.assertEqual(CarrySnapshot.objects.count(), 1)

