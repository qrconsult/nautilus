from decimal import Decimal
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Order, Position
from apps.risk.models import RiskSettings
from apps.risk.services import RiskManager
from apps.strategies.models import CarryPosition


class RiskGuardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='risk-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Risk Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.other_account = ExchangeAccount.objects.create(
            user=self.user, name='Risk OKX', exchange_id='okx',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.foreign_pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.other_account, base_asset='BTC',
        )
        RiskSettings.objects.all().delete()
        self.policy = RiskSettings.objects.create(
            max_risk_per_trade_pct=Decimal('1.0'),
            max_daily_drawdown_pct=Decimal('3.0'),
            max_total_drawdown_pct=Decimal('10.0'),
            max_open_positions=2,
            max_leverage=3,
            cooldown_after_loss_minutes=0,
            is_active=True,
        )

    def _validate(self, **overrides):
        kwargs = dict(
            account=self.account, pair=self.pair, side='LONG',
            desired_size_usd=Decimal('100'), entry_price=Decimal('100'),
            stop_price=Decimal('95'),
        )
        kwargs.update(overrides)
        return RiskManager.validate_new_position(**kwargs)

    def _closed_position(self, pnl, closed_at=None, account=None):
        return Position.objects.create(
            account=account or self.account, pair=self.pair, mode='PAPER',
            side='LONG', status='CLOSED', entry_price=Decimal('100'),
            exit_price=Decimal('100'), size=Decimal('1'),
            realized_pnl=Decimal(str(pnl)),
            closed_at=closed_at or timezone.now(),
        )

    def test_valid_trade_approved(self):
        ok, reason = self._validate()
        self.assertTrue(ok, reason)

    def test_stop_is_mandatory(self):
        ok, reason = self._validate(entry_price=None, stop_price=None)
        self.assertFalse(ok)
        self.assertIn('Стоп', reason)

    def test_stop_on_wrong_side_rejected(self):
        ok, reason = self._validate(stop_price=Decimal('105'))
        self.assertFalse(ok)
        self.assertIn('ниже', reason)

        ok, reason = self._validate(side='SHORT', stop_price=Decimal('95'))
        self.assertFalse(ok)
        self.assertIn('выше', reason)

    def test_invalid_side_rejected(self):
        ok, _ = self._validate(side='BUY')
        self.assertFalse(ok)

    def test_risk_per_trade_limit(self):
        # Риск = 1000 * |100-80|/100 = $200, лимит $10
        ok, reason = self._validate(desired_size_usd=Decimal('1000'), stop_price=Decimal('80'))
        self.assertFalse(ok)
        self.assertIn('Риск сделки', reason)

    def test_leverage_limit(self):
        # Риск = 4000 * 0.1/100 = $4 (в пределах), но размер 4x баланса > max 3x
        ok, reason = self._validate(desired_size_usd=Decimal('4000'), stop_price=Decimal('99.9'))
        self.assertFalse(ok)
        self.assertIn('leverage', reason.lower())

    def test_pair_from_foreign_account_rejected(self):
        ok, reason = self._validate(pair=self.foreign_pair)
        self.assertFalse(ok)
        self.assertIn('бирж', reason)

    def test_open_positions_limit(self):
        for _ in range(2):
            Position.objects.create(
                account=self.account, pair=self.pair, mode='PAPER',
                side='LONG', status='OPEN', entry_price=Decimal('100'),
                size=Decimal('1'),
            )
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('too many open positions', reason.lower())

    def test_daily_drawdown_blocks(self):
        self._closed_position(-31)
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('дневной', reason.lower())

    def test_total_drawdown_blocks(self):
        self._closed_position(
            -101,
            closed_at=timezone.now() - timedelta(days=2),
        )
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('общий', reason.lower())

    def test_cooldown_after_loss_blocks(self):
        self.policy.cooldown_after_loss_minutes = 60
        self.policy.save(update_fields=['cooldown_after_loss_minutes'])
        self._closed_position(-5, closed_at=timezone.now() - timedelta(minutes=10))
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('Cooldown', reason)

        # Тот же убыток, но старше кулдауна — не блокирует
        Position.objects.all().delete()
        self._closed_position(-5, closed_at=timezone.now() - timedelta(minutes=90))
        ok, reason = self._validate()
        self.assertTrue(ok, reason)

    def test_zero_balance_rejected(self):
        self.account.balance_usdt = Decimal('0')
        self.account.save(update_fields=['balance_usdt'])
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('insufficient balance', reason.lower())

    def _carry_position(self, mode='PAPER'):
        return CarryPosition.objects.create(
            account=self.account, pair=self.pair, mode=mode, status='OPEN',
            spot_symbol='BTC/USDT', perp_symbol=self.pair.symbol,
            spot_qty=Decimal('0.5'), perp_qty=Decimal('0.5'),
            spot_entry_price=Decimal('100'), perp_entry_price=Decimal('100'),
            spot_current_price=Decimal('100'), perp_current_price=Decimal('100'),
            capital_usd=Decimal('100'), leverage=Decimal('2'),
        )

    def test_closed_carry_loss_counts_toward_daily_drawdown(self):
        pos = self._carry_position(mode='PAPER')
        pos.status = 'CLOSED'
        pos.realized_pnl = Decimal('-31')
        pos.closed_at = timezone.now()
        pos.save(update_fields=['status', 'realized_pnl', 'closed_at'])

        ok, reason = self._validate()

        self.assertFalse(ok)
        self.assertIn('дневной', reason.lower())

    def test_kill_switch_closes_paper_carry_pair(self):
        pos = self._carry_position(mode='PAPER')

        result = RiskManager.execute_kill_switch(self.account)

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.close_reason, 'KILL SWITCH')
        self.assertEqual(result['closed_carry_positions'], 1)
        self.assertEqual(result['errors'], [])

    def test_kill_switch_never_closes_live_carry_locally(self):
        pos = self._carry_position(mode='LIVE')

        result = RiskManager.execute_kill_switch(self.account)

        pos.refresh_from_db()
        self.assertEqual(pos.status, 'OPEN')
        self.assertTrue(any('LIVE carry' in error for error in result['errors']))

    def test_kill_switch_keeps_partial_live_close_open(self):
        self.account.api_key = 'test-key'
        self.account.api_secret = 'test-secret'
        self.account.save(update_fields=['api_key', 'api_secret'])
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG', status='OPEN',
            entry_price=Decimal('100'), current_price=Decimal('100'), size=Decimal('1'),
            stop_loss_price=Decimal('90'),
        )
        gateway = MagicMock()
        gateway.close_market_order.return_value = {
            'id': 'close-1', 'filled': Decimal('0.4'), 'price': Decimal('110'), 'fee': Decimal('0'),
        }
        gateway.fetch_balance_usdt.return_value = Decimal('1000')
        gateway.place_stop_order.return_value = {'id': 'stop-new', 'price': Decimal('90')}

        with patch('apps.execution.exchange_gateway.ExchangeGateway', return_value=gateway), \
             patch('apps.execution.services.ExchangeGateway', return_value=gateway):
            result = RiskManager.execute_kill_switch(self.account)

        pos.refresh_from_db()
        close_order = Order.objects.get(position=pos, order_type='MARKET')
        self.assertEqual(pos.status, 'OPEN')
        self.assertEqual(pos.size, Decimal('0.60000000'))
        self.assertEqual(close_order.status, 'FILLED')
        self.assertEqual(close_order.filled_amount, Decimal('0.4'))
        self.assertEqual(result['closed_positions'], 0)
        self.assertEqual(result['cancelled_orders'], 0)
        self.assertTrue(Order.objects.filter(position=pos, order_type='STOP_MARKET', status='NEW').exists())
        self.assertEqual(len(result['errors']), 1)
        self.assertIn('частично', result['errors'][0].lower())

    def test_kill_switch_does_not_mark_order_cancelled_on_exchange_cancel_failure(self):
        self.account.api_key = 'test-key'
        self.account.api_secret = 'test-secret'
        self.account.save(update_fields=['api_key', 'api_secret'])
        stuck_order = Order.objects.create(
            account=self.account, symbol=self.pair.symbol,
            exchange_order_id='ex-stuck-1', order_type='LIMIT',
            side='LONG', status='NEW', amount=Decimal('1'),
        )
        gateway = MagicMock()
        gateway.cancel_order.return_value = False
        gateway.fetch_open_orders.return_value = []

        with patch('apps.execution.exchange_gateway.ExchangeGateway', return_value=gateway):
            result = RiskManager.execute_kill_switch(self.account)

        stuck_order.refresh_from_db()
        self.assertEqual(stuck_order.status, 'NEW')
        self.assertEqual(result['cancelled_orders'], 0)
        self.assertTrue(any('ex-stuck-1' in e for e in result['errors']))

    def test_kill_switch_sets_persistent_halt_flag_and_blocks_new_entries(self):
        RiskManager.execute_kill_switch(self.account)
        self.account.refresh_from_db()
        self.assertTrue(self.account.kill_switch_active)

        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('kill switch', reason.lower())

    def test_kill_switch_sweeps_orphan_exchange_orders_preserving_open_stops(self):
        self.account.api_key = 'test-key'
        self.account.api_secret = 'test-secret'
        self.account.save(update_fields=['api_key', 'api_secret'])
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='LIVE', side='LONG', status='OPEN',
            entry_price=Decimal('100'), current_price=Decimal('100'), size=Decimal('1'),
            stop_loss_price=Decimal('90'),
        )
        Order.objects.create(
            position=pos, account=self.account, symbol=self.pair.symbol,
            exchange_order_id='stop-keep-1', order_type='STOP_MARKET',
            side='SHORT', status='NEW', price=Decimal('90'), amount=Decimal('1'),
        )
        gateway = MagicMock()
        gateway.close_market_order.return_value = {
            'id': 'c-1', 'filled': Decimal('0.5'), 'price': Decimal('100'), 'fee': Decimal('0'),
        }
        gateway.fetch_balance_usdt.return_value = Decimal('1000')
        gateway.place_stop_order.return_value = {'id': 'stop-keep-1', 'price': Decimal('90')}
        gateway.fetch_open_orders.return_value = [
            {'id': 'stop-keep-1', 'symbol': self.pair.symbol},
            {'id': 'orphan-limit-1', 'symbol': self.pair.symbol},
        ]
        gateway.cancel_order.return_value = True

        with patch('apps.execution.exchange_gateway.ExchangeGateway', return_value=gateway), \
             patch('apps.execution.services.ExchangeGateway', return_value=gateway):
            RiskManager.execute_kill_switch(self.account)

        cancelled_ids = [c.args[1] for c in gateway.cancel_order.call_args_list]
        self.assertIn('orphan-limit-1', cancelled_ids)
        self.assertNotIn('stop-keep-1', cancelled_ids)

    def test_kill_switch_manual_position_does_not_apply_slippage(self):
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', side='LONG', status='OPEN',
            entry_price=Decimal('100'), current_price=Decimal('100'), size=Decimal('1'),
            stop_loss_price=Decimal('90'),
        )
        RiskManager.execute_kill_switch(self.account)
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, Decimal('100.00000000'))

    def test_drawdown_includes_open_unrealized_loss(self):
        Position.objects.create(
            account=self.account, pair=self.pair, mode='PAPER', side='LONG', status='OPEN',
            entry_price=Decimal('100'), current_price=Decimal('69'), size=Decimal('1'),
            unrealized_pnl=Decimal('-31.00'),
        )
        ok, reason = self._validate()
        self.assertFalse(ok)
        self.assertIn('дневной', reason.lower())
