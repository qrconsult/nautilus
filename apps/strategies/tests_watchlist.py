from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import SignalPlanLink
from apps.strategies.resolver import (
    evaluate_active_strategy,
    evaluate_active_strategy_multitf,
    evaluate_plan_links,
    required_candle_timeframes,
)
from apps.strategies.watchlist import enabled_links, plan_timeframes


class SignalPlanLinkModelTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )

    def test_duplicate_link_is_rejected(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        with self.assertRaises(IntegrityError):
            SignalPlanLink.objects.create(
                pair=self.pair, strategy='trend_breakout', timeframe='1d',
            )

    def test_ordering_puts_lower_priority_first(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='volatility_squeeze', timeframe='12h', priority=10,
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        self.assertEqual(
            [link.strategy for link in SignalPlanLink.objects.all()],
            ['trend_breakout', 'volatility_squeeze'],
        )

    def test_account_is_research_only_by_default_false(self):
        self.assertFalse(self.account.research_only)


class WatchlistResolverTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.btc = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.doge = TradingPair.objects.create(
            symbol='DOGE/USDT:USDT', exchange=self.account, base_asset='DOGE',
        )
        SignalPlanLink.objects.create(
            pair=self.btc, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        SignalPlanLink.objects.create(
            pair=self.btc, strategy='triple_supertrend', timeframe='1d', priority=5,
        )
        SignalPlanLink.objects.create(
            pair=self.doge, strategy='volatility_squeeze', timeframe='12h', priority=10,
        )

    def test_plan_timeframes_returns_link_timeframes(self):
        self.assertEqual(plan_timeframes(self.account), ('12h', '1d'))

    def test_plan_timeframes_is_not_empty_without_links(self):
        SignalPlanLink.objects.all().delete()
        self.assertEqual(plan_timeframes(self.account), ('1h', '4h'))

    def test_required_candle_timeframes_watchlist_uses_account(self):
        self.assertEqual(
            required_candle_timeframes('WATCHLIST', account=self.account),
            ('12h', '1d'),
        )

    def test_links_are_scoped_to_account(self):
        other = ExchangeAccount.objects.create(
            name='Other', exchange_id='bybit', is_testnet=True,
        )
        self.assertEqual(enabled_links(other), [])

    @patch('apps.strategies.services.TrendBreakoutStrategy.analyze')
    def test_watchlist_returns_link_strategy_with_its_timeframe(self, mock_analyze):
        mock_analyze.return_value = {
            'action': 'LONG', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'entry_price': 100.0, 'stop_loss': 95.0, 'take_profit': 110.0,
        }
        res = evaluate_active_strategy(
            self.btc, self.account, timeframe='1h', strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['action'], 'LONG')
        self.assertEqual(res['timeframe'], '1d')
        self.assertEqual(res['source'], 'builtin')

    def test_pair_outside_plan_returns_hold(self):
        stranger = TradingPair.objects.create(
            symbol='XRP/USDT:USDT', exchange=self.account, base_asset='XRP',
        )
        res = evaluate_active_strategy(
            stranger, self.account, strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['action'], 'HOLD')

    @patch('apps.strategies.services.TripleSuperTrendStrategy.analyze')
    @patch('apps.strategies.services.TrendBreakoutStrategy.analyze')
    def test_plan_links_evaluates_every_link_of_pair(self, mock_breakout, mock_triple):
        mock_breakout.return_value = {
            'action': 'HOLD', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'reason': 'нет пробоя',
        }
        mock_triple.return_value = {
            'action': 'LONG', 'strategy': 'triple_supertrend', 'timeframe': '1d',
            'entry_price': 100.0, 'stop_loss': 95.0, 'take_profit': 110.0,
        }
        res = evaluate_plan_links(self.btc, self.account)
        self.assertEqual(
            [item['strategy'] for item in res],
            ['trend_breakout', 'triple_supertrend'],
        )
        self.assertEqual([item['action'] for item in res], ['HOLD', 'LONG'])

    def test_plan_links_returns_nothing_for_pair_outside_plan(self):
        stranger = TradingPair.objects.create(
            symbol='XRP/USDT:USDT', exchange=self.account, base_asset='XRP',
        )
        self.assertEqual(evaluate_plan_links(stranger, self.account), [])

    def test_unknown_strategy_in_plan_is_skipped(self):
        SignalPlanLink.objects.create(
            pair=self.doge, strategy='no_such_strategy', timeframe='1d', priority=0,
        )
        res = evaluate_active_strategy(
            self.doge, self.account, strategy_mode='WATCHLIST',
        )
        self.assertIn(res['action'], ('HOLD', 'LONG', 'SHORT'))

    def test_multitf_watchlist_returns_single_evaluation_without_matrix(self):
        res = evaluate_active_strategy_multitf(
            self.doge, self.account, strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['tf_matrix'], [])
        self.assertEqual(res['evals_by_tf'], {})

    @patch('apps.strategies.resolver.StrategyStudioService.get_active_strategy')
    def test_watchlist_takes_precedence_over_custom_studio_recipe(self, mock_active):
        mock_active.return_value = {
            'id': 'custom_x', 'name': 'Custom', 'builtin': False, 'timeframe': '4h',
        }
        res = evaluate_active_strategy(
            self.btc, self.account, strategy_mode='WATCHLIST',
        )
        self.assertNotEqual(res.get('source'), 'studio')


class SeedWatchlistCommandTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research BINANCE_VISION', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        for symbol in (
            'BTC/USDT:USDT', 'ETH/USDT:USDT', 'BNB/USDT:USDT', 'DOGE/USDT:USDT',
            'AVAX/USDT:USDT', 'SOL/USDT:USDT', 'XLM/USDT:USDT', 'AAVE/USDT:USDT',
        ):
            TradingPair.objects.create(
                symbol=symbol, exchange=self.account, base_asset=symbol.split('/')[0],
            )

    def test_seed_creates_twelve_links(self):
        call_command('seed_watchlist', stdout=StringIO())
        self.assertEqual(SignalPlanLink.objects.count(), 12)

    def test_seed_is_idempotent(self):
        call_command('seed_watchlist', stdout=StringIO())
        call_command('seed_watchlist', stdout=StringIO())
        self.assertEqual(SignalPlanLink.objects.count(), 12)

    def test_seed_skips_missing_pairs_without_failing(self):
        TradingPair.objects.filter(symbol='AAVE/USDT:USDT').delete()
        out = StringIO()
        call_command('seed_watchlist', stdout=out)
        self.assertEqual(SignalPlanLink.objects.count(), 11)
        self.assertIn('AAVE', out.getvalue())

    def test_dry_run_creates_nothing(self):
        call_command('seed_watchlist', '--dry-run', stdout=StringIO())
        self.assertEqual(SignalPlanLink.objects.count(), 0)


class WatchlistAdminAndSelectorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='staff-user', password='x', is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )

    def test_watchlist_mode_is_persisted_by_signals_desk(self):
        self.client.force_login(self.user)
        resp = self.client.post('/signals/', {
            'action': 'set_strategy_mode',
            'account_id': self.account.id,
            'scan_strategy': 'WATCHLIST',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            SystemGlobalSettings.get_settings().strategy_mode, 'WATCHLIST',
        )

    def test_radar_accepts_watchlist_without_changing_global_mode(self):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'AUTO'
        gs.save(update_fields=['strategy_mode'])
        self.client.force_login(self.user)
        resp = self.client.get(
            f'/signals/?account_id={self.account.id}&radar_strategy=WATCHLIST',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['radar_strategy'], 'WATCHLIST')

    def test_plan_link_is_editable_in_admin(self):
        from django.contrib import admin

        from apps.strategies.admin import SignalPlanLinkAdmin

        self.assertIsInstance(admin.site._registry[SignalPlanLink], SignalPlanLinkAdmin)
        self.assertIn('is_enabled', SignalPlanLinkAdmin.list_editable)
        self.assertIn('priority', SignalPlanLinkAdmin.list_editable)

    def test_account_admin_shows_research_only(self):
        from django.contrib import admin

        from apps.exchanges.admin import ExchangeAccountAdmin

        model_admin = admin.site._registry[ExchangeAccount]
        self.assertIsInstance(model_admin, ExchangeAccountAdmin)
        self.assertIn('research_only', ExchangeAccountAdmin.list_display)
        self.assertIn('research_only', ExchangeAccountAdmin.list_filter)
