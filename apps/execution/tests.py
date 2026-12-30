import os
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.exchange_gateway import ExchangeGateway, ExchangeGatewayError
from apps.execution.models import Order, Position, ReconciliationEvent, TradeProposal
from apps.execution.services import ExecutionEngine, PartialLiveCloseError
from apps.execution.streaming import (
    RealtimeMonitor,
    StreamUnavailable,
    build_pro_exchange,
    resolve_stream_symbols,
)
from apps.market_data.models import Candle, DerivativesMetric
from apps.risk.models import RiskSettings
from apps.risk.services import RiskManager
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import BacktestResult, LabJob
from apps.strategies.studio import config_hash as studio_config_hash


class ExecutionTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='exec-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Exec Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        RiskSettings.objects.all().delete()
        RiskSettings.objects.create(
            max_risk_per_trade_pct=Decimal('1.0'),
            max_daily_drawdown_pct=Decimal('100.0'),
            max_total_drawdown_pct=Decimal('100.0'),
            max_open_positions=10,
            max_leverage=10,
            cooldown_after_loss_minutes=0,
            is_active=True,
        )
        # Most tests assert exact paper economics; slippage has its own test.
        self._paper_slippage = ExecutionEngine.PAPER_SLIPPAGE_PCT
        ExecutionEngine.PAPER_SLIPPAGE_PCT = Decimal('0')
        self.addCleanup(
            setattr, ExecutionEngine, 'PAPER_SLIPPAGE_PCT', self._paper_slippage,
        )

    def _open_long(self, tp=None, stop=Decimal('95'), size=Decimal('100'), price=Decimal('100')):
        return ExecutionEngine.open_position(
            self.account, self.pair, 'LONG', size, price, stop,
            take_profit_price=tp, mode='PAPER',
        )


class HybridProposalTests(ExecutionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        self.profile.has_completed_onboarding = True
        self.profile.save(update_fields=['has_completed_onboarding'])

    def _proposal(self, **overrides):
        defaults = dict(
            account=self.account, pair=self.pair, mode='PAPER', side='LONG',
            size_usd=Decimal('100'), entry_price=Decimal('100'),
            stop_loss_price=Decimal('95'), take_profit_price=Decimal('110'),
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        defaults.update(overrides)
        return TradeProposal.objects.create(**defaults)

    def test_confirm_proposal_executes_and_marks_confirmed(self):
        proposal = self._proposal()
        response = self.client.post(reverse('dashboard'), {
            'action': 'confirm_proposal',
            'proposal_id': proposal.id,
        })
        self.assertEqual(response.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'CONFIRMED')
        self.assertTrue(
            Position.objects.filter(
                account=self.account, pair=self.pair, status='OPEN',
            ).exists()
        )

    def test_reject_proposal_does_not_open_position(self):
        proposal = self._proposal()
        self.client.post(reverse('dashboard'), {
            'action': 'reject_proposal',
            'proposal_id': proposal.id,
        })
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'REJECTED')
        self.assertFalse(
            Position.objects.filter(account=self.account, status='OPEN').exists()
        )

    def test_expired_proposal_is_not_executed(self):
        proposal = self._proposal(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.client.post(reverse('dashboard'), {
            'action': 'confirm_proposal',
            'proposal_id': proposal.id,
        })
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'EXPIRED')
        self.assertFalse(
            Position.objects.filter(account=self.account, status='OPEN').exists()
        )


class PaperEconomicsTests(ExecutionTestCase):
    def test_close_charges_both_fees_and_updates_balance(self):
        pos = self._open_long()
        balance_before = self.account.balance_usdt
        ExecutionEngine.finalize_close(pos, Decimal('104'), 'manual')

        pos.refresh_from_db()
        self.account.refresh_from_db()
        expected_net = Decimal('3.898')  # 4 - 0.05 - 0.052
        self.assertAlmostEqual(float(pos.realized_pnl), float(expected_net), places=4)
        self.assertAlmostEqual(
            float(self.account.balance_usdt), float(balance_before + expected_net), places=4
        )
        self.assertEqual(pos.status, 'CLOSED')

    def test_live_entry_fee_uses_exchange_reported_value(self):
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        Order.objects.create(
            position=pos, order_type='MARKET', side='LONG', status='FILLED',
            price=Decimal('100'), amount=Decimal('1'), fee=Decimal('1.00'),
        )
        ExecutionEngine.finalize_close(
            pos, Decimal('100'), 'manual', exchange_already_closed=True,
            exchange_order_id='close-1',
        )
        pos.refresh_from_db()
        # gross 0 - exchange entry fee 1.00 - estimated exit fee 0.05
        self.assertEqual(pos.realized_pnl, Decimal('-1.0500'))

    def test_take_profit_triggers_and_fills_at_tp(self):
        pos = self._open_long(tp=Decimal('104'))
        updates = ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('105')}
        )
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('104'))
        self.assertGreater(pos.realized_pnl, 0)
        self.assertTrue(any('тейк' in u.lower() for u in updates))
        self.assertTrue(
            Order.objects.filter(position=pos, order_type='TAKE_PROFIT_MARKET', status='FILLED').exists()
        )

    def test_paper_slippage_worsens_entry_and_exit(self):
        ExecutionEngine.PAPER_SLIPPAGE_PCT = Decimal('0.0005')
        pos = self._open_long(tp=Decimal('104'))
        self.assertEqual(pos.entry_price, Decimal('100.05000000'))

        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('105')}
        )
        pos.refresh_from_db()
        self.assertEqual(pos.exit_price, Decimal('103.94800000'))
        self.assertLess(pos.exit_price, Decimal('104'))

    def test_stop_loss_triggers(self):
        pos = self._open_long()
        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('94')}
        )
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertLess(pos.realized_pnl, 0)
        # Гэп через стоп: закрытие по текущей цене 94 (хуже стопа 95) + комиссии
        self.assertLess(pos.realized_pnl, Decimal('-5.9'))
        self.assertGreaterEqual(pos.realized_pnl, Decimal('-6.2'))

    def test_breakeven_and_trailing_move_stop_up(self):
        pos = self._open_long()
        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('102')}
        )
        pos.refresh_from_db()
        self.assertGreaterEqual(pos.stop_loss_price, Decimal('100'))
        self.assertEqual(pos.status, 'OPEN')

        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('94')}
        )
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')

    def test_unrealized_pnl_includes_signed_funding(self):
        pos = self._open_long()
        now = timezone.now()
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now - timedelta(hours=2),
            funding_rate=Decimal('0.001'), open_interest=Decimal('0'),
            mark_price=Decimal('100'), next_funding_time=now - timedelta(hours=1),
        )
        Position.objects.filter(pk=pos.pk).update(
            last_funding_at=now - timedelta(hours=3), current_price=Decimal('100'),
        )
        pos.refresh_from_db()

        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('100')}
        )
        pos.refresh_from_db()
        # LONG платит положительный funding: 1 BTC * 100 * 0.001 = $0.10
        self.assertAlmostEqual(float(pos.funding_paid), -0.1, places=6)
        self.assertAlmostEqual(float(pos.unrealized_pnl), -0.1, places=6)


class FundingAccrualTests(ExecutionTestCase):
    def _cross_funding_boundary(self, pos, rate, now, side='LONG'):
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now - timedelta(hours=2),
            funding_rate=Decimal(str(rate)), open_interest=Decimal('0'),
            mark_price=Decimal('100'), next_funding_time=now - timedelta(hours=1),
        )
        Position.objects.filter(pk=pos.pk).update(
            last_funding_at=now - timedelta(hours=3), current_price=Decimal('100'),
        )
        pos.refresh_from_db()
        return ExecutionEngine.accrue_funding(pos, now=now)

    def test_long_pays_positive_funding_and_it_hits_realized_pnl(self):
        pos = self._open_long()
        accrued = self._cross_funding_boundary(pos, '0.001', timezone.now())
        self.assertAlmostEqual(float(accrued), -0.1, places=6)

        pos.save()
        ExecutionEngine.finalize_close(pos, Decimal('100'), 'manual')
        pos.refresh_from_db()
        # 0 движения - 0.05 вход - 0.05 выход + (-0.10 funding) = -0.20
        self.assertAlmostEqual(float(pos.realized_pnl), -0.2, places=4)

    def test_short_receives_positive_funding(self):
        pos = ExecutionEngine.open_position(
            self.account, self.pair, 'SHORT', Decimal('100'),
            Decimal('100'), Decimal('105'), mode='PAPER',
        )
        accrued = self._cross_funding_boundary(pos, '0.001', timezone.now())
        self.assertAlmostEqual(float(accrued), 0.1, places=6)

    def test_funding_boundary_is_not_double_charged(self):
        pos = self._open_long()
        now = timezone.now()
        first = self._cross_funding_boundary(pos, '0.001', now)
        second = ExecutionEngine.accrue_funding(pos, now=now)
        self.assertAlmostEqual(float(first), -0.1, places=6)
        self.assertEqual(second, Decimal('0'))


class KillSwitchTests(ExecutionTestCase):
    def test_kill_switch_closes_paper_positions(self):
        pos = self._open_long()
        Position.objects.filter(pk=pos.pk).update(current_price=Decimal('101'))
        pos.refresh_from_db()

        result = RiskManager.execute_kill_switch(self.account)
        pos.refresh_from_db()
        self.assertEqual(result['closed_positions'], 1)
        self.assertEqual(result['errors'], [])
        self.assertEqual(pos.status, 'CLOSED')
        self.assertAlmostEqual(float(pos.realized_pnl), 0.8995, places=4)


class LiveGatewayGuardTests(ExecutionTestCase):
    def test_live_requires_api_keys(self):
        with self.assertRaises(ExchangeGatewayError) as ctx:
            ExchangeGateway(self.account)
        self.assertIn('API', str(ctx.exception))

    def test_real_money_requires_explicit_confirmation(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.is_testnet = False
        self.account.save()

        with patch.dict(os.environ, {'LIVE_TRADING_CONFIRM': ''}):
            with self.assertRaises(ExchangeGatewayError) as ctx:
                ExchangeGateway(self.account)
        self.assertIn('LIVE_TRADING_CONFIRM', str(ctx.exception))


class RiskBasedSizingTests(ExecutionTestCase):
    def test_size_is_risk_budget_divided_by_stop_distance(self):
        # 1% от $1000 = $10 риска; стоп 5% => notional $200.
        size = ExecutionEngine.calculate_position_size(
            self.account, self.pair, Decimal('100'), Decimal('95')
        )
        self.assertEqual(size, Decimal('200.00'))

    def test_size_scales_with_yolo_capital_allocation(self):
        # 35% of $1000 = $350 capital; 1% risk = $3.5; 5% stop => $70 notional.
        size = ExecutionEngine.calculate_position_size(
            self.account, self.pair, Decimal('100'), Decimal('95'),
            capital_pct=Decimal('35'),
        )
        self.assertEqual(size, Decimal('70.00'))

    def test_size_respects_position_notional_cap(self):
        policy = RiskSettings.objects.get(is_active=True)
        policy.max_position_pct = Decimal('10')
        policy.save()
        size = ExecutionEngine.calculate_position_size(
            self.account, self.pair, Decimal('100'), Decimal('95')
        )
        self.assertEqual(size, Decimal('100.00'))

    def test_gross_exposure_limit_blocks_new_position(self):
        policy = RiskSettings.objects.get(is_active=True)
        policy.max_gross_exposure_pct = Decimal('50')
        policy.save()
        Position.objects.create(
            account=self.account, pair=self.pair, side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('4'), stop_loss_price=Decimal('95'),
        )
        is_safe, reason = RiskManager.validate_new_position(
            self.account, self.pair, 'LONG', Decimal('200'),
            entry_price=Decimal('100'), stop_price=Decimal('95'),
        )
        self.assertFalse(is_safe)
        self.assertIn('Gross exposure', reason)

    def test_correlation_limit_blocks_correlated_same_side_position(self):
        policy = RiskSettings.objects.get(is_active=True)
        policy.max_correlated_exposure_pct = Decimal('50')
        policy.correlation_threshold = Decimal('0.70')
        policy.save()

        other_pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.account, base_asset='ETH',
        )
        start = timezone.now() - timedelta(hours=90)
        for index in range(90):
            close = Decimal(str(100 + index))
            timestamp = start + timedelta(hours=index)
            for pair in (self.pair, other_pair):
                Candle.objects.create(
                    pair=pair, timeframe='1h', timestamp=timestamp,
                    open=close, high=close, low=close, close=close,
                    volume=Decimal('1'),
                )

        Position.objects.create(
            account=self.account, pair=other_pair, side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('4'), stop_loss_price=Decimal('95'),
        )
        is_safe, reason = RiskManager.validate_new_position(
            self.account, self.pair, 'LONG', Decimal('200'),
            entry_price=Decimal('100'), stop_price=Decimal('95'),
        )
        self.assertFalse(is_safe)
        self.assertIn('Correlation exposure', reason)

    def test_size_returns_zero_below_exchange_minimum(self):
        self.pair.min_notional = Decimal('500')
        self.pair.save()
        size = ExecutionEngine.calculate_position_size(
            self.account, self.pair, Decimal('100'), Decimal('95')
        )
        self.assertEqual(size, Decimal('0'))

    def test_open_rejects_below_min_notional(self):
        self.pair.min_notional = Decimal('500')
        self.pair.save()
        with self.assertRaises(ValueError) as ctx:
            self._open_long(size=Decimal('100'))
        self.assertIn('минимального notional', str(ctx.exception))

    def test_live_finalize_requires_exchange_confirmation(self):
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        with self.assertRaises(RuntimeError):
            ExecutionEngine.finalize_close(pos, Decimal('100'), 'manual')
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')


class ExchangeGatewayReconciliationTests(ExecutionTestCase):
    def setUp(self):
        super().setUp()
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        self.gateway = ExchangeGateway(self.account)
        self.gateway.exchange = MagicMock()

    def test_bybit_stop_fetch_passes_stop_and_acknowledged(self):
        self.gateway.exchange.fetch_order.return_value = {'id': 'stop-1', 'status': 'open'}
        result = self.gateway.fetch_order('stop-1', self.pair.symbol, stop=True)
        self.assertEqual(result['status'], 'open')
        self.gateway.exchange.fetch_order.assert_called_once_with(
            'stop-1', self.pair.symbol, {'acknowledged': True, 'stop': True},
        )

    def test_open_orders_merges_regular_and_trigger_orders(self):
        self.gateway.exchange.fetch_open_orders.side_effect = [
            [{'id': 'entry-1'}, {'id': 'stop-1'}],
            [{'id': 'stop-1'}, {'id': 'stop-2'}],
            [],
            [],
        ]
        orders = self.gateway.fetch_open_orders(self.pair.symbol)
        self.assertEqual({order['id'] for order in orders}, {'entry-1', 'stop-1', 'stop-2'})


class IdempotencyTests(ExecutionTestCase):
    def test_bybit_client_order_id_is_mapped_to_order_link_id(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        gateway = ExchangeGateway(self.account)
        params = gateway._client_params('abc123')
        self.assertEqual(params['clientOrderId'], 'abc123')
        self.assertEqual(params['orderLinkId'], 'abc123')

    def test_binance_client_order_id_is_mapped_to_new_client_order_id(self):
        self.account.exchange_id = 'binance'
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        gateway = ExchangeGateway(self.account)
        params = gateway._client_params('abc123')
        self.assertEqual(params['newClientOrderId'], 'abc123')

    def test_fill_uses_exchange_amount_and_converts_bnb_fee(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        gateway = ExchangeGateway(self.account)
        gateway._spot_exchange = MagicMock()
        gateway._spot_exchange.fetch_ticker.return_value = {'last': '600'}

        fill = gateway._extract_fill(
            {
                'id': 'entry-1', 'status': 'closed', 'filled': '0.4',
                'average': '100', 'fee': {'cost': '0.001', 'currency': 'BNB'},
            },
            symbol=self.pair.symbol,
        )

        self.assertEqual(fill['filled'], Decimal('0.4'))
        self.assertEqual(fill['fee'], Decimal('0.600'))
        gateway._spot_exchange.fetch_ticker.assert_called_once_with('BNB/USDT')

    def test_fill_without_confirmed_amount_is_rejected(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        gateway = ExchangeGateway(self.account)

        with self.assertRaises(ExchangeGatewayError):
            gateway._extract_fill({'id': 'entry-unknown', 'status': 'closed'}, symbol=self.pair.symbol)


class LiveExecutionSafetyTests(ExecutionTestCase):
    def test_entry_client_id_is_persisted_before_exchange_submit(self):
        def submit(symbol, side, amount, client_order_id=None):
            pending = Order.objects.get(client_order_id=client_order_id)
            self.assertIsNone(pending.position_id)
            self.assertEqual(pending.account, self.account)
            self.assertEqual(pending.symbol, symbol)
            self.assertEqual(pending.status, 'NEW')
            return {
                'id': 'entry-1', 'price': Decimal('100'),
                'filled': amount, 'fee': Decimal('0.1'),
            }

        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.amount_to_precision.return_value = Decimal('1')
            gateway.fetch_balance_usdt.return_value = None
            gateway.open_market_order.side_effect = submit
            gateway.price_to_precision.return_value = Decimal('95')
            gateway.place_stop_order.return_value = {'id': 'stop-1', 'price': Decimal('95')}
            position = ExecutionEngine._open_live(
                self.account, self.pair, 'LONG', Decimal('100'), Decimal('100'),
                Decimal('95'), None,
            )

        entry = Order.objects.get(position=position, order_type='MARKET')
        self.assertEqual(entry.client_order_id, gateway.open_market_order.call_args.kwargs['client_order_id'])
        self.assertEqual(position.size, Decimal('1'))

    def test_partial_live_close_resizes_position_and_replaces_stop(self):
        position = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('110'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        entry = Order.objects.create(
            position=position, order_type='MARKET', side='LONG', status='FILLED',
            amount=Decimal('1'), filled_amount=Decimal('1'), fee=Decimal('0.10'),
        )
        stop = Order.objects.create(
            position=position, order_type='STOP_MARKET', side='SHORT', status='NEW',
            exchange_order_id='stop-old', price=Decimal('95'), amount=Decimal('1'),
        )

        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.fetch_balance_usdt.return_value = None
            gateway.close_market_order.return_value = {
                'id': 'close-1', 'price': Decimal('110'),
                'filled': Decimal('0.4'), 'fee': Decimal('0.02'),
            }
            gateway.place_stop_order.return_value = {'id': 'stop-new', 'price': Decimal('95')}
            gateway.cancel_order.return_value = True
            with self.assertRaises(PartialLiveCloseError):
                ExecutionEngine._close_live_position(position, 'manual close')

        position.refresh_from_db()
        entry.refresh_from_db()
        stop.refresh_from_db()
        partial = Order.objects.get(exchange_order_id='close-1')
        self.assertEqual(position.status, 'OPEN')
        self.assertEqual(position.size, Decimal('0.60000000'))
        self.assertEqual(position.realized_pnl, Decimal('3.9400'))
        self.assertEqual(entry.fee, Decimal('0.060000'))
        self.assertEqual(partial.filled_amount, Decimal('0.40000000'))
        self.assertEqual(partial.status, 'FILLED')
        self.assertEqual(stop.exchange_order_id, 'stop-new')

    def test_open_live_rechecks_unresolved_entry_after_lock(self):
        """When an unresolved entry Order already exists, _open_live must
        recheck after lock acquisition, raise ExchangeGatewayError, and
        NOT call gateway.open_market_order."""
        # Create an unresolved entry order (no position, status NEW/FILLED)
        Order.objects.create(
            account=self.account,
            symbol=self.pair.symbol,
            client_order_id='existing-entry-order',
            order_type='MARKET',
            side='LONG',
            status='NEW',
            amount=Decimal('1'),
        )

        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.amount_to_precision.return_value = Decimal('1')

            with self.assertRaises(ExchangeGatewayError) as ctx:
                ExecutionEngine._open_live(
                    self.account, self.pair, 'LONG', Decimal('100'),
                    Decimal('100'), Decimal('95'), None,
                )

            self.assertIn('уже есть входной ордер', str(ctx.exception))
            # The gateway must NOT have been asked to submit any order.
            gateway.open_market_order.assert_not_called()

    def test_open_live_acquires_account_lock_before_rechecks(self):
        """Verify select_for_update() on ExchangeAccount is acquired before
        risk revalidation and the unresolved_entry recheck for LIVE entries.
        On SQLite select_for_update is a no-op, so we assert call ordering."""
        from django.db.models.query import QuerySet

        call_order = []
        original_sfu = QuerySet.select_for_update
        original_validate = RiskManager.validate_new_position

        def tracking_sfu(self, *args, **kwargs):
            if self.model is ExchangeAccount:
                call_order.append('select_for_update')
            return original_sfu(self, *args, **kwargs)

        def tracking_validate(*args, **kwargs):
            call_order.append('validate_new_position')
            return original_validate(*args, **kwargs)

        # Create an unresolved entry so the recheck path is exercised.
        Order.objects.create(
            account=self.account,
            symbol=self.pair.symbol,
            client_order_id='existing-entry-for-lock-test',
            order_type='MARKET',
            side='LONG',
            status='NEW',
            amount=Decimal('1'),
        )

        with patch.object(QuerySet, 'select_for_update', tracking_sfu):
            with patch.object(RiskManager, 'validate_new_position', tracking_validate):
                with self.assertRaises(ExchangeGatewayError):
                    ExecutionEngine._open_live(
                        self.account, self.pair, 'LONG', Decimal('100'),
                        Decimal('100'), Decimal('95'), None,
                    )

        self.assertIn('select_for_update', call_order)
        self.assertIn('validate_new_position', call_order)
        # The lock must be acquired BEFORE risk revalidation.
        self.assertLess(
            call_order.index('select_for_update'),
            call_order.index('validate_new_position'),
        )

    def test_open_live_unverified_submit_persists_entry_order_and_blocks_retry(self):
        """When gateway.open_market_order raises ExchangeGatewayError and
        fetch_order_by_client_id returns no confirmed fill, the entry Order
        must still exist with status NEW and position__isnull=True. A second
        _open_live call must be blocked by unresolved_entry and must NOT call
        open_market_order again. A ReconciliationEvent must be persisted."""
        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.amount_to_precision.return_value = Decimal('1')
            gateway.open_market_order.side_effect = ExchangeGatewayError('submit failed')
            gateway.fetch_order_by_client_id.return_value = None

            with self.assertRaises(ExchangeGatewayError):
                ExecutionEngine._open_live(
                    self.account, self.pair, 'LONG', Decimal('100'),
                    Decimal('100'), Decimal('95'), None,
                )

            # The entry Order must still exist with status NEW and no position.
            entry = Order.objects.filter(
                account=self.account,
                symbol=self.pair.symbol,
                position__isnull=True,
                order_type='MARKET',
                status='NEW',
            ).first()
            self.assertIsNotNone(entry, 'Entry Order should persist after unverified submit')

            # A ReconciliationEvent must be persisted.
            self.assertTrue(
                ReconciliationEvent.objects.filter(
                    account=self.account,
                    kind='RECONCILIATION_UNVERIFIED',
                ).exists(),
                'ReconciliationEvent should be persisted',
            )

            # A second _open_live call must be blocked by unresolved_entry
            # and must NOT call open_market_order again.
            gateway.open_market_order.reset_mock()
            with self.assertRaises(ExchangeGatewayError) as ctx:
                ExecutionEngine._open_live(
                    self.account, self.pair, 'LONG', Decimal('100'),
                    Decimal('100'), Decimal('95'), None,
                )
            self.assertIn('уже есть входной ордер', str(ctx.exception))
            gateway.open_market_order.assert_not_called()

    def test_open_live_syncs_balance_to_caller_original_account(self):
        """After a successful _open_live, the caller's original `account`
        object must reflect the balance synchronized from the exchange.
        `sync_live_balance` must be called with the original `account`
        object (not the `locked_account` from select_for_update), so the
        caller's in-memory object is updated."""
        synced_balance = Decimal('950.50')
        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.amount_to_precision.return_value = Decimal('1')
            gateway.fetch_balance_usdt.return_value = synced_balance
            gateway.open_market_order.return_value = {
                'id': 'entry-1', 'price': Decimal('100'),
                'filled': Decimal('1'), 'fee': Decimal('0.1'),
            }
            gateway.price_to_precision.return_value = Decimal('95')
            gateway.place_stop_order.return_value = {'id': 'stop-1', 'price': Decimal('95')}

            position = ExecutionEngine._open_live(
                self.account, self.pair, 'LONG', Decimal('100'),
                Decimal('100'), Decimal('95'), None,
            )

        # The caller's original account object must have the synced balance.
        self.assertEqual(self.account.balance_usdt, synced_balance)
        # The DB must also reflect it.
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, synced_balance)

    def test_partial_live_close_keeps_fill_committed_when_stop_replace_fails(self):
        position = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('110'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        Order.objects.create(
            position=position, order_type='MARKET', side='LONG', status='FILLED',
            amount=Decimal('1'), filled_amount=Decimal('1'), fee=Decimal('0.10'),
        )
        Order.objects.create(
            position=position, order_type='STOP_MARKET', side='SHORT', status='NEW',
            exchange_order_id='stop-old', price=Decimal('95'), amount=Decimal('1'),
        )

        with patch('apps.execution.services.ExchangeGateway') as gateway_class, \
             patch.object(ExecutionEngine, '_set_stop', side_effect=RuntimeError('stop api down')):
            gateway = gateway_class.return_value
            gateway.fetch_balance_usdt.return_value = None
            gateway.close_market_order.return_value = {
                'id': 'close-partial-1', 'price': Decimal('110'),
                'filled': Decimal('0.4'), 'fee': Decimal('0.02'),
            }
            with self.assertRaises(PartialLiveCloseError):
                ExecutionEngine._close_live_position(position, 'stop fail test')

        position.refresh_from_db()
        partial = Order.objects.get(exchange_order_id='close-partial-1')
        self.assertEqual(position.status, 'OPEN')
        self.assertEqual(position.size, Decimal('0.60000000'))
        self.assertEqual(position.realized_pnl, Decimal('3.9400'))
        self.assertEqual(partial.status, 'FILLED')
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='STOP_FAILURE', severity='CRITICAL',
            ).exists()
        )

    def test_close_live_position_acquires_select_for_update_lock(self):
        from django.db.models.query import QuerySet

        position = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('105'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        sfu_models = []
        original_sfu = QuerySet.select_for_update

        def tracking_sfu(self, *args, **kwargs):
            sfu_models.append(self.model)
            return original_sfu(self, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', tracking_sfu), \
             patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.fetch_balance_usdt.return_value = None
            gateway.close_market_order.return_value = {
                'id': 'close-lock-1', 'price': Decimal('105'),
                'filled': Decimal('1'), 'fee': Decimal('0.05'),
            }
            ExecutionEngine._close_live_position(position, 'lock test')

        self.assertIn(Position, sfu_models)

    def test_open_live_unresolved_entry_blocks_opposite_side(self):
        Order.objects.create(
            account=self.account,
            symbol=self.pair.symbol,
            client_order_id='existing-short-entry',
            order_type='MARKET',
            side='SHORT',
            status='NEW',
            amount=Decimal('1'),
        )

        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            with self.assertRaises(ExchangeGatewayError) as ctx:
                ExecutionEngine._open_live(
                    self.account, self.pair, 'LONG', Decimal('100'),
                    Decimal('100'), Decimal('95'), None,
                )
            self.assertIn('уже есть входной ордер', str(ctx.exception))
            gateway.open_market_order.assert_not_called()

    def test_open_live_db_error_cancels_exchange_stop_and_prepersists_emergency_close(self):
        with patch('apps.execution.services.ExchangeGateway') as gateway_class, \
             patch('apps.execution.services.Position.objects.create', side_effect=RuntimeError('db write boom')):
            gateway = gateway_class.return_value
            gateway.amount_to_precision.return_value = Decimal('1')
            gateway.open_market_order.return_value = {
                'id': 'entry-db-err', 'price': Decimal('100'),
                'filled': Decimal('1'), 'fee': Decimal('0.1'),
            }
            gateway.price_to_precision.return_value = Decimal('95')
            gateway.place_stop_order.return_value = {'id': 'stop-orphan-1', 'price': Decimal('95')}
            gateway.cancel_order.return_value = True
            gateway.close_market_order.return_value = {
                'id': 'ec-close-1', 'price': Decimal('99.9'),
                'filled': Decimal('1'), 'fee': Decimal('0.1'),
            }

            with self.assertRaises(RuntimeError):
                ExecutionEngine._open_live(
                    self.account, self.pair, 'LONG', Decimal('100'),
                    Decimal('100'), Decimal('95'), None,
                )

            gateway.cancel_order.assert_called_once_with(self.pair.symbol, 'stop-orphan-1')
            stop_order = Order.objects.get(
                account=self.account, symbol=self.pair.symbol, order_type='STOP_MARKET',
            )
            self.assertEqual(stop_order.status, 'CANCELLED')
            ec_order = Order.objects.get(exchange_order_id='ec-close-1')
            self.assertEqual(ec_order.status, 'FILLED')
            self.assertEqual(ec_order.filled_amount, Decimal('1.00000000'))

    def test_finalize_close_does_not_mark_order_cancelled_when_exchange_cancel_fails(self):
        position = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('105'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )
        stop = Order.objects.create(
            position=position, account=self.account, symbol=self.pair.symbol,
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            exchange_order_id='stop-stuck-1', price=Decimal('95'), amount=Decimal('1'),
        )

        with patch('apps.execution.services.ExchangeGateway') as gateway_class:
            gateway = gateway_class.return_value
            gateway.cancel_order.return_value = False
            gateway.fetch_balance_usdt.return_value = None
            ExecutionEngine.finalize_close(
                position, Decimal('105'), reason='manual',
                order_type='MARKET', exchange_already_closed=True,
            )

        stop.refresh_from_db()
        self.assertEqual(stop.status, 'NEW')
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
            ).exists()
        )


class ReconciliationTests(ExecutionTestCase):
    def _live_position(self):
        return Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG',
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('1'), stop_loss_price=Decimal('95'),
        )

    def test_api_failure_does_not_close_local_position(self):
        pos = self._live_position()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = None
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        pos.refresh_from_db()
        self.assertEqual(updates, [])
        self.assertEqual(pos.status, 'OPEN')

    def test_confirmed_exchange_close_is_recorded(self):
        pos = self._live_position()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = []
        gateway.return_value.fetch_my_trades.return_value = [{
            'id': 'fill-1', 'side': 'sell', 'price': '99', 'amount': '1',
            'timestamp': int(timezone.now().timestamp() * 1000),
            'fee': {'cost': '0.05'},
        }]
        gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
        gateway.return_value.cancel_order.return_value = True
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('99'))
        self.assertTrue(any('синхронизирован' in u for u in updates))
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='PHANTOM_CLOSE',
            ).exists()
        )

    def test_closed_stop_order_confirms_close_when_fills_unavailable(self):
        pos = self._live_position()
        Order.objects.create(
            position=pos, client_order_id='stop-1', exchange_order_id='stop-1',
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            price=Decimal('95'), amount=Decimal('1'),
        )
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = []
        gateway.return_value.fetch_my_trades.return_value = None
        gateway.return_value.fetch_order.return_value = {
            'id': 'stop-1', 'status': 'closed', 'average': '94',
            'fee': {'cost': '0.02'},
        }
        gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
        gateway.return_value.cancel_order.return_value = True
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('94'))
        self.assertTrue(any('синхронизирован' in u for u in updates))

    def test_missing_fill_evidence_does_not_fake_close(self):
        pos = self._live_position()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = []
        gateway.return_value.fetch_my_trades.return_value = None
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')
        self.assertTrue(any('не подтверждено' in u for u in updates))
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='RECONCILIATION_UNVERIFIED',
            ).exists()
        )

    def test_missing_exchange_stop_is_restored(self):
        pos = self._live_position()
        old = Order.objects.create(
            position=pos, client_order_id='old-stop', exchange_order_id='stop-old',
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            price=Decimal('95'), amount=Decimal('1'),
        )
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = []
        gateway.return_value.fetch_order.return_value = {'status': 'canceled'}
        gateway.return_value.place_stop_order.return_value = {'id': 'stop-new'}
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        old.refresh_from_db()
        self.assertEqual(old.status, 'CANCELLED')
        new = Order.objects.get(position=pos, status='NEW')
        self.assertEqual(new.exchange_order_id, 'stop-new')
        self.assertTrue(any('восстановлен' in u for u in updates))
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='STOP_RESTORED',
            ).exists()
        )

    def test_existing_exchange_stop_is_not_duplicated(self):
        pos = self._live_position()
        Order.objects.create(
            position=pos, client_order_id='stop-1', exchange_order_id='stop-1',
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            price=Decimal('95'), amount=Decimal('1'),
        )
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = [{
            'id': 'stop-1', 'clientOrderId': 'stop-1',
            'side': 'sell', 'type': 'stop_market',
        }]
        try:
            ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        gateway.return_value.place_stop_order.assert_not_called()
        self.assertEqual(
            Order.objects.filter(position=pos, order_type='STOP_MARKET').count(), 1,
        )

    def test_stop_missing_from_list_but_open_is_not_duplicated(self):
        pos = self._live_position()
        old = Order.objects.create(
            position=pos, client_order_id='stop-1', exchange_order_id='stop-1',
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            price=Decimal('95'), amount=Decimal('1'),
        )
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = []
        gateway.return_value.fetch_order.return_value = {'status': 'open'}
        try:
            ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        old.refresh_from_db()
        self.assertEqual(old.status, 'NEW')
        gateway.return_value.place_stop_order.assert_not_called()

    def test_unknown_stop_status_does_not_create_duplicate(self):
        pos = self._live_position()
        old = Order.objects.create(
            position=pos, client_order_id='stop-1', exchange_order_id='stop-1',
            order_type='STOP_MARKET', side='SHORT', status='NEW',
            price=Decimal('95'), amount=Decimal('1'),
        )
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = []
        gateway.return_value.fetch_order.return_value = None
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        old.refresh_from_db()
        self.assertEqual(old.status, 'NEW')
        gateway.return_value.place_stop_order.assert_not_called()
        self.assertTrue(any('статус стопа не подтверждён' in u for u in updates))
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='STOP_FAILURE',
            ).exists()
        )

    def test_take_profit_order_is_not_adopted_as_stop(self):
        pos = self._live_position()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = [{
            'id': 'tp-1', 'clientOrderId': 'tp-1', 'side': 'sell',
            'type': 'take_profit_market', 'stopPrice': '110', 'amount': '1',
        }]
        gateway.return_value.place_stop_order.return_value = {'id': 'stop-new'}
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        gateway.return_value.place_stop_order.assert_called_once()
        self.assertFalse(Order.objects.filter(exchange_order_id='tp-1').exists())
        self.assertTrue(Order.objects.filter(exchange_order_id='stop-new', status='NEW').exists())
        self.assertTrue(any('восстановлен' in u for u in updates))

    def test_untracked_exchange_stop_is_adopted(self):
        pos = self._live_position()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': self.pair.symbol, 'contracts': 1, 'side': 'long'},
        ]
        gateway.return_value.fetch_open_orders.return_value = [{
            'id': 'stop-external', 'clientOrderId': 'external-1',
            'side': 'sell', 'type': 'stop_market', 'stopPrice': '95',
            'amount': '1',
        }]
        try:
            updates = ExecutionEngine.reconcile_live_positions(
                self.account, {self.pair.symbol: Decimal('100')}
            )
        finally:
            patch.stopall()
        adopted = Order.objects.get(position=pos, status='NEW')
        self.assertEqual(adopted.exchange_order_id, 'stop-external')
        self.assertTrue(any('принят существующий' in u for u in updates))
        gateway.return_value.place_stop_order.assert_not_called()

    def test_orphan_exchange_position_creates_critical_event(self):
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_open_positions.return_value = [
            {'symbol': 'ETH/USDT:USDT', 'contracts': 1, 'side': 'long'},
        ]
        try:
            updates = ExecutionEngine.reconcile_live_positions(self.account, {})
        finally:
            patch.stopall()
        self.assertTrue(any('ORPHAN' in u for u in updates))
        event = ReconciliationEvent.objects.filter(
            account=self.account, kind='ORPHAN_POSITION',
        ).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.severity, 'CRITICAL')


class KillSwitchCommandTests(ExecutionTestCase):
    def test_command_requires_confirmation(self):
        pos = self._open_long()
        with self.assertRaises(CommandError):
            call_command('kill_switch', account=self.account.id)
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')

    def test_command_closes_paper_position(self):
        pos = self._open_long()
        call_command('kill_switch', account=self.account.id, confirm=True)
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.closed_at is not None, True)


class ReconciliationCommandTests(ExecutionTestCase):
    def test_command_requires_api_keys(self):
        with self.assertRaises(CommandError):
            call_command('reconcile', account=self.account.id)

    def test_command_runs_reconciliation(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.save()
        gateway = patch('apps.execution.services.ExchangeGateway').start()
        gateway.return_value.fetch_balance_usdt.return_value = Decimal('999')
        gateway.return_value.fetch_open_positions.return_value = []
        try:
            call_command('reconcile', account=self.account.id)
        finally:
            patch.stopall()
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, Decimal('999'))


class UserIsolationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='iso-a', password='x')
        self.other = User.objects.create_user(username='iso-b', password='x')
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        UserTradingProfile.objects.create(user=self.other, has_completed_onboarding=True)

        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Iso A', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.other_account = ExchangeAccount.objects.create(
            user=self.other, name='Iso B', exchange_id='okx',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='AAA/USDT:USDT', exchange=self.account, base_asset='AAA',
        )
        self.other_pair = TradingPair.objects.create(
            symbol='BBB/USDT:USDT', exchange=self.other_account, base_asset='BBB',
        )
        now = timezone.now()
        for p in (self.pair, self.other_pair):
            DerivativesMetric.objects.create(
                pair=p, timestamp=now, funding_rate=Decimal('0'),
                open_interest=Decimal('0'), mark_price=Decimal('100'),
            )
        for i in range(30):
            for p in (self.pair, self.other_pair):
                Candle.objects.create(
                    pair=p, timeframe='1h', timestamp=now - timedelta(hours=30 - i),
                    open=Decimal('100'), high=Decimal('101'), low=Decimal('99'),
                    close=Decimal('100'), volume=Decimal('1'),
                )

    def test_foreign_account_id_cannot_be_selected(self):
        self.client.force_login(self.user)
        response = self.client.get('/?account_id=%s' % self.other_account.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['account'].id, self.account.id)
        self.assertNotIn(self.other_account, list(response.context['accounts']))

    def test_candles_api_rejects_foreign_pair(self):
        self.client.force_login(self.user)
        response = self.client.get(
            '/api/candles/?symbol=BBB/USDT:USDT&account_id=%s' % self.other_account.id
        )
        self.assertEqual(response.status_code, 404)

    def test_candles_api_returns_own_pair(self):
        self.client.force_login(self.user)
        response = self.client.get(
            '/api/candles/?symbol=AAA/USDT:USDT&account_id=%s' % self.account.id
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['candles']), 30)

    def test_anonymous_cannot_read_apis(self):
        self.assertEqual(self.client.get('/api/candles/?symbol=AAA/USDT:USDT').status_code, 302)
        self.assertEqual(self.client.get('/api/logs/').status_code, 302)


class RealtimeStreamTests(ExecutionTestCase):
    """Realtime ticker/order events must update local state without opening orders."""

    def _live_position(self, side='LONG', stop=Decimal('95')):
        return Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side=side,
            entry_price=Decimal('100'), current_price=Decimal('100'),
            size=Decimal('1'), stop_loss_price=stop,
        )

    def _live_stop_order(self, pos):
        return Order.objects.create(
            position=pos,
            exchange_order_id='stop-1',
            order_type='STOP_MARKET',
            side='SHORT' if pos.side == 'LONG' else 'LONG',
            status='NEW',
            price=pos.stop_loss_price,
            amount=pos.size,
        )

    def test_paper_tick_closes_take_profit_immediately(self):
        pos = self._open_long(tp=Decimal('104'))

        updates = RealtimeMonitor.handle_ticker(
            self.account, {'symbol': self.pair.symbol, 'last': '105'},
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('104'))
        self.assertTrue(updates)

    def test_live_tick_updates_price_but_does_not_close_locally(self):
        pos = self._live_position(stop=Decimal('95'))

        updates = RealtimeMonitor.handle_ticker(
            self.account, {'symbol': self.pair.symbol, 'last': '94'},
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(pos.current_price, Decimal('94'))
        self.assertEqual(updates, [])

    def test_live_stop_fill_closes_position_and_marks_stop_filled(self):
        pos = self._live_position(stop=Decimal('95'))
        stop = self._live_stop_order(pos)

        with patch('apps.execution.services.ExchangeGateway') as gateway:
            gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
            updates = RealtimeMonitor.handle_order_update(self.account, {
                'id': 'stop-1',
                'status': 'closed',
                'average': '94.90',
                'filled': '1',
                'fee': {'cost': '0.05'},
            })

        pos.refresh_from_db()
        stop.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('94.90'))
        self.assertEqual(stop.status, 'FILLED')
        self.assertEqual(stop.filled_amount, Decimal('1'))
        self.assertTrue(updates)
        self.assertTrue(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='STREAM_FILL', symbol=self.pair.symbol,
            ).exists()
        )

    def test_duplicate_stop_fill_is_idempotent(self):
        pos = self._live_position(stop=Decimal('95'))
        stop = self._live_stop_order(pos)
        payload = {
            'id': 'stop-1', 'status': 'closed', 'average': '94.90',
            'filled': '1', 'fee': {'cost': '0.05'},
        }

        with patch('apps.execution.services.ExchangeGateway') as gateway:
            gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
            RealtimeMonitor.handle_order_update(self.account, payload)
            second_updates = RealtimeMonitor.handle_order_update(self.account, payload)

        pos.refresh_from_db()
        stop.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(stop.status, 'FILLED')
        self.assertEqual(second_updates, [])
        self.assertEqual(
            ReconciliationEvent.objects.filter(
                account=self.account, kind='STREAM_FILL',
            ).count(),
            1,
        )

    def test_modes_filter_prevents_live_local_close(self):
        pos = self._live_position(stop=Decimal('95'))

        updates = ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal('94')}, modes={'PAPER'},
        )

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(updates, [])

    def test_private_stream_requires_api_keys(self):
        with self.assertRaises(StreamUnavailable):
            build_pro_exchange(self.account, require_credentials=True)

    def test_private_stream_rejects_real_money_without_confirmation(self):
        self.account.api_key = 'key'
        self.account.api_secret = 'secret'
        self.account.is_testnet = False
        self.account.save()

        with patch.dict(os.environ, {'LIVE_TRADING_CONFIRM': ''}):
            with self.assertRaises(StreamUnavailable):
                build_pro_exchange(self.account, require_credentials=True)

    def test_unknown_order_is_ignored(self):
        updates = RealtimeMonitor.handle_order_update(self.account, {
            'id': 'not-ours', 'status': 'closed', 'average': '100',
        })
        self.assertEqual(updates, [])

    def test_symbol_resolution_prefers_open_positions_then_explicit_list(self):
        self.assertEqual(resolve_stream_symbols(self.account), [self.pair.symbol])
        self.assertEqual(
            resolve_stream_symbols(self.account, explicit=['ETH/USDT:USDT', '']),
            ['ETH/USDT:USDT'],
        )

    def test_stale_open_update_does_not_downgrade_filled_order(self):
        pos = self._live_position(stop=Decimal('95'))
        stop = self._live_stop_order(pos)

        with patch('apps.execution.services.ExchangeGateway') as gateway:
            gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
            RealtimeMonitor.handle_order_update(self.account, {
                'id': 'stop-1', 'status': 'closed', 'average': '94.90', 'filled': '1',
            })
            updates = RealtimeMonitor.handle_order_update(self.account, {
                'id': 'stop-1', 'status': 'open', 'filled': '0',
            })

        stop.refresh_from_db()
        self.assertEqual(stop.status, 'FILLED')
        self.assertEqual(updates, [])

    def test_retry_after_crash_finishes_open_position(self):
        pos = self._live_position(stop=Decimal('95'))
        stop = self._live_stop_order(pos)
        # Simulate a previous process that persisted the fill but crashed
        # before finalizing the position.
        stop.status = 'FILLED'
        stop.save(update_fields=['status'])

        with patch('apps.execution.services.ExchangeGateway') as gateway:
            gateway.return_value.fetch_balance_usdt.return_value = Decimal('1000')
            updates = RealtimeMonitor.handle_order_update(self.account, {
                'id': 'stop-1', 'status': 'closed', 'average': '94.90', 'filled': '1',
            })

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertTrue(updates)

    def test_command_rejects_missing_account(self):
        with self.assertRaises(CommandError):
            call_command('run_stream', account=999999, mode='price', duration=0.1)

    def test_command_user_mode_requires_keys(self):
        with self.assertRaises(CommandError):
            call_command('run_stream', account=self.account.id, mode='user', duration=0.1)


class ResearchJobTests(ExecutionTestCase):
    """Research запускается фоновой задачей, а не в HTTP-запросе."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.job = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=self.pair,
            params_json={'symbol': self.pair.symbol, 'strategy': 'moderate_trend'},
            status='DONE', stage='done', progress_pct=100,
            result_json={
                'ok': True, 'backtest_result_id': 1, 'status': 'PASSED',
                'oos_net_return_pct': 1.5, 'deflated_sharpe': 0.4,
            },
            created_by_id=self.user.id,
        )

    def _params(self, **overrides):
        params = {
            'symbol': self.pair.symbol, 'strategy': 'trend_breakout',
            'timeframe': '4h', 'train_days': 90, 'test_days': 30, 'step_days': 30,
        }
        params.update(overrides)
        return params

    def test_research_get_with_job_id_polls_and_does_not_run_backtest_inline(self):
        self.client.force_login(self.user)
        with patch('apps.execution.views.BacktestEngine.run_walk_forward') as mock_run:
            resp = self.client.get('/research/?account_id=1&job_id=' + str(self.job.id))
        mock_run.assert_not_called()
        self.assertContains(resp, 'job-progress')

    def test_research_get_without_job_id_uses_latest_job_for_pair_within_24h(self):
        stale = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=self.pair,
            params_json=self._params(), status='DONE', created_by_id=self.user.id,
        )
        LabJob.objects.filter(id=stale.id).update(started_at=timezone.now() - timedelta(days=2))
        resp = self.client.get(
            f'/research/?account_id={self.account.id}&symbol={self.pair.symbol}'
        )
        self.assertContains(resp, 'job-progress')
        self.assertContains(resp, str(self.job.id))
        self.assertNotContains(resp, str(stale.id))

    def test_research_get_has_no_js_confirm(self):
        resp = self.client.get('/research/')
        self.assertNotContains(resp, "confirm('Запустить walk-forward")

    def test_research_post_enqueues_job_and_redirects_with_job_id(self):
        with patch('apps.execution.views.BacktestEngine.run_walk_forward') as mock_run:
            resp = self.client.post('/research/', {
                'action': 'run_backtest', 'account_id': self.account.id,
                'symbol': self.pair.symbol, 'strategy': 'moderate_trend',
                'timeframe': '1h', 'train_days': '90', 'test_days': '30',
                'step_days': '30', 'cs_lookback': '14', 'cs_top_k': '3',
            })
        mock_run.assert_not_called()
        self.assertEqual(resp.status_code, 302)
        job = LabJob.objects.filter(
            kind='research_wf', created_by_id=self.user.id,
        ).exclude(id=self.job.id).first()
        self.assertIsNotNone(job)
        self.assertIn(f'job_id={job.id}', resp['Location'])
        self.assertEqual(job.params_json['symbol'], self.pair.symbol)
        self.assertEqual(job.params_json['strategy'], 'moderate_trend')

    def test_executor_resolves_pair_from_account_and_symbol_without_job_pair(self):
        job = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=None,
            params_json=self._params(), status='QUEUED', created_by_id=self.user.id,
        )
        fake_result = MagicMock(
            id=77, status='PASSED', oos_net_return_pct=2.5, oos_trades=12,
            deflated_sharpe=0.8,
            deflated_sharpe_multiplicity=0.8,
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            approved_for_live=True,
        )
        with patch(
            'apps.strategies.backtest.BacktestEngine.run_walk_forward',
            return_value=fake_result,
        ) as mock_run:
            LabJobManager._execute_job(job.id)

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0].id, self.pair.id)
        self.assertEqual(kwargs['strategy'], 'trend_breakout')
        self.assertEqual(kwargs['timeframe'], '4h')
        self.assertEqual(kwargs['train_days'], 90)
        self.assertEqual(kwargs['test_days'], 30)
        self.assertEqual(kwargs['step_days'], 30)
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')
        self.assertEqual(job.result_json['backtest_result_id'], 77)
        self.assertEqual(job.result_json['deflated_sharpe'], 0.8)
        self.assertNotIn('fold_results', job.result_json)

    def test_executor_refuses_studio_hash_mismatch(self):
        cfg = {'id': 'preset_triple_st', 'name': 'Preset', 'config_hash': 'a1' * 32}
        job = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=self.pair,
            params_json=self._params(
                strategy='studio_rules', config_id=cfg['id'], config_hash='b2' * 32,
            ),
            status='QUEUED', created_by_id=self.user.id,
        )
        with patch(
            'apps.strategies.studio.StrategyStudioService.list_strategies',
            return_value=[cfg],
        ), patch(
            'apps.strategies.backtest.BacktestEngine.run_walk_forward',
        ) as mock_run:
            LabJobManager._execute_job(job.id)

        mock_run.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertIn('хэш', job.error_text.lower())

    def test_executor_passes_bound_studio_recipe_as_grid(self):
        cfg = {
            'id': 'preset_triple_st',
            'name': 'Preset',
            'timeframe': '4h',
            'rules': {'ema_trend': {'enabled': True, 'period': 200}},
        }
        cfg['config_hash'] = studio_config_hash(cfg)
        job = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=self.pair,
            params_json=self._params(
                strategy='studio_rules', config_id=cfg['id'],
                config_hash=cfg['config_hash'],
            ),
            status='QUEUED', created_by_id=self.user.id,
        )
        fake_result = MagicMock(
            id=88, status='PASSED', oos_net_return_pct=3.0, oos_trades=7,
            deflated_sharpe=0.9,
            deflated_sharpe_multiplicity=0.9,
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            approved_for_live=True,
        )
        with patch(
            'apps.strategies.studio.StrategyStudioService.list_strategies',
            return_value=[cfg],
        ), patch(
            'apps.strategies.backtest.BacktestEngine.run_walk_forward',
            return_value=fake_result,
        ) as mock_run:
            LabJobManager._execute_job(job.id)

        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.kwargs['grid'][0]['id'], cfg['id'])
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')
        self.assertEqual(job.result_json['backtest_result_id'], 88)

    def _backtest_result(self, **overrides):
        defaults = dict(
            pair=self.pair,
            strategy='trend_breakout',
            timeframe='1h',
            engine_version='wf-v1',
            status='PASSED',
            approved_for_live=True,
            data_end=timezone.now() - timedelta(days=2),
            oos_net_return_pct=Decimal('1.5'),
            oos_max_drawdown_pct=Decimal('3.0'),
            oos_trades=5,
            deflated_sharpe=Decimal('0.4'),
            deflated_sharpe_multiplicity=Decimal('0.4'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
        )
        defaults.update(overrides)
        return BacktestResult.objects.create(**defaults)

    def _final_proposal(self, strategy, pnl=Decimal('10')):
        return TradeProposal.objects.create(
            account=self.account, pair=self.pair, mode='PAPER', side='LONG',
            size_usd=Decimal('100'), entry_price=Decimal('100'),
            stop_loss_price=Decimal('95'), take_profit_price=Decimal('110'),
            expires_at=timezone.now() + timedelta(minutes=30),
            signal={'strategy': strategy},
            outcome_status='TP_HIT', outcome_is_final=True,
            outcome_pnl_usd=pnl, outcome_r=1.0, outcome_mode='SIMULATED',
        )

    def test_research_history_shows_engine_version_and_outcome(self):
        self._backtest_result()
        resp = self.client.get('/research/?account_id=1')
        self.assertContains(resp, 'Движок')
        self.assertContains(resp, 'Реальный исход')
        assert any('age_days' in row for row in resp.context['results'])
        row = resp.context['results'][0]
        self.assertEqual(row['engine_version'], 'wf-v1')
        self.assertIsNotNone(row['data_end'])
        self.assertIsNone(row['real_outcome'])

    def test_research_history_links_studio_outcome_by_config_id(self):
        self._backtest_result(
            strategy='studio_rules',
            params={'studio_config_id': 'preset_triple_st', 'config_hash': 'a1' * 32},
        )
        self._final_proposal('preset_triple_st')
        resp = self.client.get(f'/research/?account_id={self.account.id}')
        row = resp.context['results'][0]
        self.assertIsNotNone(row['real_outcome'])
        self.assertEqual(row['real_outcome']['strategy'], 'preset_triple_st')
        self.assertEqual(row['real_outcome']['wins'], 1)

    def test_research_history_studio_outcome_falls_back_to_alias(self):
        self._backtest_result(
            strategy='studio_rules',
            params={'studio_config_id': 'missing_cfg', 'config_hash': 'b2' * 32},
        )
        self._final_proposal('studio_active', pnl=Decimal('-4'))
        resp = self.client.get(f'/research/?account_id={self.account.id}')
        row = resp.context['results'][0]
        self.assertIsNotNone(row['real_outcome'])
        self.assertEqual(row['real_outcome']['strategy'], 'studio_active')
        self.assertEqual(row['real_outcome']['losses'], 1)

    def test_research_history_cs_ranking_marks_stale_ranking(self):
        stale_ts = timezone.now() - timedelta(days=3)
        fake_ranking = {
            'available': True,
            'as_of': stale_ts,
            'timeframe': '1d',
            'lookback_bars': 14,
            'top_k': 3,
            'universe_size': 10,
            'longs': [],
            'shorts': [],
        }
        with patch(
            'apps.strategies.cross_sectional.CrossSectionalMomentumEngine.get_live_ranking',
            return_value=fake_ranking,
        ):
            resp = self.client.get(f'/research/?account_id={self.account.id}')
        self.assertTrue(resp.context['cs_ranking']['stale'])
        self.assertContains(resp, 'Кросс-секционный рейтинг старше 1 суток')

    def test_research_history_downgrades_stale_live_badge(self):
        self._backtest_result(
            data_end=timezone.now() - timedelta(days=3),
            is_oos_positive=True,
            oos_trades=40,
            deflated_sharpe=Decimal('0.96'),
            deflated_sharpe_multiplicity=Decimal('0.96'),
        )
        resp = self.client.get(f'/research/?account_id={self.account.id}')
        self.assertContains(resp, 'LIVE · устарело')
        self.assertNotContains(resp, '<span class="ds-badge ds-badge-long">LIVE</span>')

    def test_research_history_keeps_fresh_live_badge(self):
        self._backtest_result(
            data_end=timezone.now() - timedelta(hours=2),
            is_oos_positive=True,
            oos_trades=40,
            deflated_sharpe=Decimal('0.96'),
            deflated_sharpe_multiplicity=Decimal('0.96'),
        )
        resp = self.client.get(f'/research/?account_id={self.account.id}')
        self.assertContains(resp, '<span class="ds-badge ds-badge-long">LIVE</span>')
        self.assertNotContains(resp, 'LIVE · устарело')
