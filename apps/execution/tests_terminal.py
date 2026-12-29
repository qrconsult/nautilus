"""Integration tests for the unified terminal REST API (Task 2)."""

import json
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine
from apps.execution.terminal_api import terminal_view
from apps.market_data.models import Candle, DerivativesMetric
from apps.risk.models import RiskSettings
from apps.strategies.models import RadarSnapshot
from apps.strategies.snapshots import RadarSnapshotService


class TerminalApiTests(TestCase):
    @override_settings(SINGLE_ADMIN_MODE=False)
    def test_preferences_cannot_skip_trading_mode_gate(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            '/api/terminal/preferences/',
            data=json.dumps({'trade_mode': 'LIVE'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.trading_mode, 'PAPER')

    def test_bootstrap_empty_reason_when_no_active_pair(self):
        self.client.force_login(self.user)
        TradingPair.objects.update(is_active=False)
        data = self.client.get('/api/terminal/bootstrap/?symbol=BTC/USDT:USDT').json()
        self.assertIn('empty_reason', data)
        self.assertIsNone(data['active_pair'])

    def test_bootstrap_returns_valid_tv_symbol(self):
        self.client.force_login(self.user)
        data = self.client.get('/api/terminal/bootstrap/').json()
        self.assertNotIn('BYBIT:BTCUSDT.P', str(data))
        self.assertTrue(data['tv_symbol'] is None or data['tv_symbol'].endswith('BTCUSDT'))

    def setUp(self):
        self.user = User.objects.create_user(username='terminal', password='secret')
        self.profile = UserTradingProfile.objects.create(
            user=self.user, has_completed_onboarding=True, trading_mode='PAPER',
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Futures (Сигналы)',
            exchange_id='bybit',
            balance_usdt=Decimal('2000.00'),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            min_notional=Decimal('5.0'),
            is_active=True,
        )
        RiskSettings.objects.create(
            name='Terminal policy',
            is_active=True,
            max_risk_per_trade_pct=Decimal('1.0'),
            max_position_pct=Decimal('50.0'),
            max_leverage=3,
            max_open_positions=5,
            max_daily_drawdown_pct=Decimal('10.0'),
            max_total_drawdown_pct=Decimal('20.0'),
        )
        self.client.force_login(self.user)

    # ---------- helpers ----------

    def _post(self, endpoint: str, payload: dict):
        return self.client.post(
            endpoint, data=json.dumps(payload), content_type='application/json',
        )

    def _action(self, payload: dict):
        return self._post('/api/terminal/action/', payload)

    def _proposal(self, **overrides):
        fields = {
            'account': self.account,
            'pair': self.pair,
            'mode': 'MANUAL',
            'side': 'LONG',
            'size_usd': Decimal('300.00'),
            'entry_price': Decimal('100.00'),
            'stop_loss_price': Decimal('95.00'),
            'reason': 'Тестовый 4h сигнал',
            'signal': {'strategy': 'triple_supertrend', 'step_r': 1.0},
            'expires_at': timezone.now() + timedelta(hours=4),
        }
        fields.update(overrides)
        return TradeProposal.objects.create(**fields)

    @staticmethod
    def _assert_no_secret_keys(value):
        forbidden = {'api_key', 'api_secret', 'api_password', 'telegram_bot_token'}
        if isinstance(value, dict):
            for key, item in value.items():
                assert key not in forbidden, f"Секретное поле в JSON: {key}"
                TerminalApiTests._assert_no_secret_keys(item)
        elif isinstance(value, list):
            for item in value:
                TerminalApiTests._assert_no_secret_keys(item)

    # ---------- 1. Terminal page + keyless bootstrap ----------

    def test_terminal_page_and_bootstrap_keyless(self):
        match = resolve('/terminal/')
        self.assertEqual(match.url_name, 'terminal')
        self.assertEqual(match.func.__name__, 'terminal_view')
        for name in (
            'api_terminal_bootstrap', 'api_terminal_chart', 'api_terminal_preferences',
            'api_terminal_watchlist', 'api_terminal_action',
        ):
            self.assertEqual(resolve(f'/api/terminal/{name.replace("api_terminal_", "")}/').url_name, name)

        response = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['account']['id'], self.account.id)
        self.assertFalse(data['account']['has_api_keys'])  # truly keyless account
        self.assertEqual(data['selected_symbol'], 'BTC/USDT:USDT')
        self.assertGreaterEqual(len(data['watchlist']), 1)
        self.assertEqual(data['preferences']['timeframe'], '4h')
        self._assert_no_secret_keys(data)

        # Keys/token may exist in the DB, but must never appear in the JSON.
        self.account.api_key = 'super-secret-api-key'
        self.account.api_secret = 'super-secret-api-secret'
        self.account.api_password = 'super-secret-password'
        self.account.save()
        gs = SystemGlobalSettings.get_settings()
        gs.telegram_bot_token = 'super-secret-telegram-token'
        gs.save()

        response = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['account']['has_api_keys'])
        self.assertTrue(data['global_settings']['telegram_configured'])
        self._assert_no_secret_keys(data)
        raw = response.content.decode('utf-8')
        for secret in (
            'super-secret-api-key', 'super-secret-api-secret',
            'super-secret-password', 'super-secret-telegram-token',
        ):
            self.assertNotIn(secret, raw)

        # Task 3 creates the template in parallel: render it when present,
        # otherwise verify terminal_view's context with a mocked render().
        if Path(settings.BASE_DIR, 'templates', 'terminal.html').exists():
            page = self.client.get(f'/terminal/?account_id={self.account.id}')
            self.assertEqual(page.status_code, 200)
        else:
            with patch('apps.execution.terminal_api.render', return_value=HttpResponse('ok')) as mock_render:
                request = RequestFactory().get(f'/terminal/?account_id={self.account.id}')
                request.user = self.user
                terminal_view(request)
                context = mock_render.call_args.args[2]
                self.assertEqual(context['terminal_config']['account_id'], self.account.id)
                self.assertEqual(context['terminal_config']['symbol'], 'BTC/USDT:USDT')
                self.assertFalse(context['is_staff'])
                self.assertEqual(context['username'], self.user.username)

    # ---------- 2. Preferences persistence ----------

    def test_preferences_persistence_and_trade_mode_sync(self):
        response = self._post('/api/terminal/preferences/', {
            'timeframe': '1h',
            'chart_engine': 'tradingview',
            'trade_mode': 'PAPER',
            'indicators': ['ema200', 'not-an-indicator', 'ema200', 'volume'],
            'bottom_tab': 'journal',
            'right_tab': 'strategy',
        })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['preferences']['timeframe'], '1h')
        self.assertEqual(data['preferences']['chart_engine'], 'tradingview')
        self.assertEqual(data['preferences']['indicators'], ['ema200', 'volume'])
        self.assertEqual(data['preferences']['bottom_tab'], 'journal')
        self.assertEqual(data['preferences']['right_tab'], 'strategy')
        self.assertEqual(data['trading_mode'], 'PAPER')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.trading_mode, 'PAPER')
        self.assertEqual(self.profile.get_terminal_preferences()['indicators'], ['ema200', 'volume'])

        response = self._post('/api/terminal/preferences/', {'trade_mode': 'MANUAL'})
        self.assertEqual(response.status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.trading_mode, 'PAPER')  # MANUAL leaves trading_mode intact
        self.assertEqual(self.profile.get_terminal_preferences()['trade_mode'], 'MANUAL')

    # ---------- 3. Watchlist add/remove ----------

    @patch('apps.execution.terminal_api.CryptoCollector')
    def test_watchlist_add_reuses_ensure_pair_and_remove_deactivates(self, mock_collector_cls):
        sol = TradingPair.objects.create(
            exchange=self.account, symbol='SOL/USDT:USDT', base_asset='SOL',
            quote_asset='USDT', min_notional=Decimal('5.0'), is_active=False,
        )
        collector = mock_collector_cls.return_value
        collector.ensure_pair.return_value = sol

        response = self._post('/api/terminal/watchlist/', {
            'action': 'add', 'account_id': self.account.id, 'symbol': 'sol',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['pair']['symbol'], 'SOL/USDT:USDT')
        collector.ensure_pair.assert_called_once_with('SOL/USDT:USDT')
        collector.fetch_and_save_candles.assert_called_once_with(
            'SOL/USDT:USDT', '4h', 260, account=self.account,
        )
        collector.fetch_and_save_derivatives.assert_called_once_with('SOL/USDT:USDT', self.account)
        sol.refresh_from_db()
        self.assertTrue(sol.is_active)

        candle = Candle.objects.create(
            pair=sol, timeframe='4h', timestamp=timezone.now() - timedelta(hours=8),
            open=Decimal('100'), high=Decimal('101'), low=Decimal('99'),
            close=Decimal('100'), volume=Decimal('10'),
        )
        response = self._post('/api/terminal/watchlist/', {
            'action': 'remove', 'account_id': self.account.id, 'symbol': 'SOL/USDT:USDT',
        })
        self.assertEqual(response.status_code, 200)
        sol.refresh_from_db()
        self.assertFalse(sol.is_active)
        self.assertTrue(Candle.objects.filter(pk=candle.pk).exists())

    # ---------- 4. Chart overlay precedence ----------

    def test_chart_price_lines_open_position_overrides_pending_proposal(self):
        closed_at = timezone.now() - timedelta(hours=8)
        Candle.objects.create(
            pair=self.pair, timeframe='4h', timestamp=closed_at,
            open=Decimal('99'), high=Decimal('102'), low=Decimal('98'),
            close=Decimal('100'), volume=Decimal('10'),
        )
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', side='LONG', status='OPEN',
            entry_price=Decimal('100.00'), current_price=Decimal('100.00'), size=Decimal('3.00'),
            stop_loss_price=Decimal('95.00'), initial_stop_price=Decimal('95.00'),
            trailing_step_r=Decimal('1.00'), strategy_name='triple_supertrend',
        )
        proposal = self._proposal(entry_price=Decimal('200.00'), stop_loss_price=Decimal('190.00'))

        response = self.client.get(
            f'/api/terminal/chart/?account_id={self.account.id}&symbol=BTC/USDT:USDT&fetch=0'
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        prices = [line['price'] for line in payload['price_lines']]
        self.assertIn(100.0, prices)
        self.assertIn(95.0, prices)
        self.assertNotIn(200.0, prices)
        self.assertTrue(any(line.get('kind') == 'ladder' for line in payload['price_lines']))
        self.assertEqual(len(payload['markers']), 1)
        self.assertLessEqual(payload['markers'][0]['time'], int(pos.opened_at.timestamp()))
        self.assertIn('signal', payload)
        self.assertIn('research_gate', payload)

        ExecutionEngine.finalize_close(
            pos, Decimal('100.00'), 'Тест', order_type='MARKET', apply_slippage=False,
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'PENDING')

        response = self.client.get(
            f'/api/terminal/chart/?account_id={self.account.id}&symbol=BTC/USDT:USDT&fetch=0'
        )
        self.assertEqual(response.status_code, 200)
        prices = [line['price'] for line in response.json()['price_lines']]
        self.assertIn(200.0, prices)
        self.assertNotIn(100.0, prices)

    # ---------- 5. Zero-key end-to-end MANUAL flow ----------

    @patch('apps.execution.services.ExchangeGateway')
    def test_zero_key_end_to_end_manual_flow(self, mock_gateway):
        from apps.execution.tests_signals import validated_signal
        from apps.strategies.services import TripleSuperTrendStrategy
        proposal = self._proposal(
            signal=validated_signal(self.pair, 'triple_supertrend', TripleSuperTrendStrategy().params),
            take_profit_price=Decimal('115'),
        )
        response = self._action({
            'action': 'take_signal', 'account_id': self.account.id, 'proposal_id': proposal.id,
        })
        self.assertEqual(response.status_code, 200, response.content)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'CONFIRMED')
        pos1 = Position.objects.get(pk=response.json()['position']['id'])
        self.assertEqual(proposal.position, pos1)
        self.assertEqual(pos1.mode, 'MANUAL')
        self.assertEqual(pos1.status, 'OPEN')

        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id,
            'symbol': 'BTC/USDT:USDT', 'side': 'LONG',
            'entry_price': '100.00', 'stop_loss': '95.00', 'size_usd': '',
        })
        self.assertEqual(response.status_code, 200, response.content)
        pos2 = Position.objects.get(pk=response.json()['position']['id'])
        self.assertGreater(pos2.size, Decimal('0'))  # auto risk sizing
        self.assertEqual(pos2.strategy_name, 'manual_custom')

        response = self._action({
            'action': 'close_position', 'account_id': self.account.id,
            'position_id': pos1.id, 'actual_exit_price': '110.00',
        })
        self.assertEqual(response.status_code, 200, response.content)
        pos1.refresh_from_db()
        self.assertEqual(pos1.status, 'CLOSED')
        self.assertGreater(pos1.realized_pnl, Decimal('0'))
        self.assertEqual(response.json()['position']['exit_price'], 110.0)
        mock_gateway.assert_not_called()

    # ---------- 6. Skip + expired proposals ----------

    def test_skip_signal_and_expired_proposal(self):
        proposal = self._proposal()
        response = self._action({
            'action': 'skip_signal', 'account_id': self.account.id, 'proposal_id': proposal.id,
        })
        self.assertEqual(response.status_code, 200)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'REJECTED')

        expired = self._proposal(expires_at=timezone.now() - timedelta(minutes=5))
        response = self._action({
            'action': 'take_signal', 'account_id': self.account.id, 'proposal_id': expired.id,
        })
        self.assertEqual(response.status_code, 400)
        expired.refresh_from_db()
        self.assertEqual(expired.status, 'EXPIRED')
        self.assertEqual(Position.objects.filter(account=self.account).count(), 0)

    # ---------- 7. PAPER close single slippage ----------

    def test_paper_close_applies_single_slippage(self):
        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id,
            'symbol': 'BTC/USDT:USDT', 'side': 'LONG', 'mode': 'PAPER',
            'entry_price': '100.00', 'stop_loss': '95.00', 'size_usd': '100.00',
        })
        self.assertEqual(response.status_code, 200, response.content)
        pos = Position.objects.get(pk=response.json()['position']['id'])
        self.assertEqual(pos.mode, 'PAPER')

        from apps.market_data import derivatives_writer
        now_utc = timezone.now().astimezone(dt_timezone.utc) if timezone.is_aware(timezone.now()) else timezone.now()
        out = derivatives_writer.write_derivatives_snapshot(
            pair=self.pair,
            event_timestamp=now_utc - timedelta(seconds=5),
            collection_timestamp=now_utc,
            evaluation_time=now_utc,
            funding_status='OK',
            oi_status='OK',
            mark_status='OK',
            spot_status='NOT_APPLICABLE',
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1'),
            mark_price=Decimal('100.00'),
            source_exchange=self.account.exchange_id,
            schema_ingestion_version='deriv-snapshot-contract-v1',
        )
        self.assertTrue(out.accepted)
        response = self._action({
            'action': 'close_position', 'account_id': self.account.id, 'position_id': pos.id,
        })
        self.assertEqual(response.status_code, 200, response.content)
        pos.refresh_from_db()
        expected = Decimal('100') * (Decimal('1') - ExecutionEngine.PAPER_SLIPPAGE_PCT)
        self.assertEqual(pos.status, 'CLOSED')
        self.assertEqual(pos.exit_price, expected)
        self.assertEqual(response.json()['exit_price'], float(expected))

    # ---------- 8. LIVE safety gates ----------

    def test_live_order_blocked_by_research_gate_and_allow_live_flag(self):
        self.account.is_testnet = True
        self.account.save(update_fields=['is_testnet'])
        proposal = self._proposal()

        gs = SystemGlobalSettings.get_settings()
        gs.allow_live_trading = False
        gs.save(update_fields=['allow_live_trading'])
        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id, 'symbol': 'BTC/USDT:USDT',
            'side': 'LONG', 'mode': 'LIVE', 'entry_price': '100', 'stop_loss': '95',
            'size_usd': '100',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('LIVE', response.json()['error'])
        self.assertEqual(Position.objects.count(), 0)

        # Global gate passes, but user profile is PAPER (not LIVE) → 403 fail-closed
        gs.allow_live_trading = True
        gs.save(update_fields=['allow_live_trading'])
        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id, 'symbol': 'BTC/USDT:USDT',
            'side': 'LONG', 'mode': 'LIVE', 'entry_price': '100', 'stop_loss': '95',
            'size_usd': '100',
        })
        self.assertEqual(response.status_code, 403)
        self.assertIn('профиле', response.json()['error'])
        self.assertEqual(Position.objects.count(), 0)

        # Now set profile to LIVE and make user staff so can_switch_trading_mode passes
        self.profile.trading_mode = 'LIVE'
        self.profile.save(update_fields=['trading_mode'])
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        # No BacktestResult exists -> ResearchGate must refuse even on testnet.
        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id, 'symbol': 'BTC/USDT:USDT',
            'side': 'LONG', 'mode': 'LIVE', 'entry_price': '100', 'stop_loss': '95',
            'size_usd': '100',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('ResearchGate', response.json()['error'])

        response = self._action({
            'action': 'take_signal', 'account_id': self.account.id,
            'proposal_id': proposal.id, 'mode': 'LIVE',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('ResearchGate', response.json()['error'])
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'PENDING')
        self.assertEqual(Position.objects.count(), 0)

    # ---------- 9. Staff-only global settings ----------

    def test_non_staff_cannot_update_global_settings(self):
        # Non-staff balance-only update still works
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'balance_usdt': '2500.00',
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, Decimal('2500.00'))

        # Non-staff with max_risk_per_trade_pct → 403 (now in STAFF_SETTING_KEYS)
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'max_risk_per_trade_pct': '1.5',
        })
        self.assertEqual(response.status_code, 403)
        self.assertIn('staff', response.json()['error'])
        self.assertEqual(RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, Decimal('1.00'))

        gs = SystemGlobalSettings.get_settings()
        original_mode, original_strategy = gs.execution_mode, gs.strategy_mode
        for key, value in (('execution_mode', 'SIGNALS'), ('strategy_mode', 'TRIPLE_SUPERTREND')):
            response = self._action({
                'action': 'update_settings', 'account_id': self.account.id, key: value,
            })
            self.assertEqual(response.status_code, 403)
            self.assertIn('staff', response.json()['error'])
        gs.refresh_from_db()
        self.assertEqual(gs.execution_mode, original_mode)
        self.assertEqual(gs.strategy_mode, original_strategy)

        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'execution_mode': 'SIGNALS', 'strategy_mode': 'TRIPLE_SUPERTREND',
            'max_risk_per_trade_pct': '1.5',
        })
        self.assertEqual(response.status_code, 200, response.content)
        gs.refresh_from_db()
        self.assertEqual(gs.execution_mode, 'SIGNALS')
        self.assertEqual(gs.strategy_mode, 'TRIPLE_SUPERTREND')
        self.assertEqual(RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, Decimal('1.50'))

        # Verify terminal page and bootstrap expose all strategy_modes from SystemGlobalSettings
        page = self.client.get(f'/?account_id={self.account.id}')
        self.assertEqual(page.status_code, 200)
        for code, _ in SystemGlobalSettings.STRATEGY_MODE_CHOICES:
            self.assertContains(page, f'value="{code}"')
        boot = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}')
        self.assertEqual(boot.status_code, 200)
        boot_modes = [m['value'] for m in boot.json()['global_settings']['strategy_modes']]
        self.assertEqual(boot_modes, [c[0] for c in SystemGlobalSettings.STRATEGY_MODE_CHOICES])

    # ---------- 9b. H-01/H-02 security regression tests ----------

    @patch('apps.execution.services.ExecutionEngine.open_position')
    def test_nonstaff_open_trade_mode_live_forbidden(self, mock_open_position):
        """H-01a: non-staff with PAPER profile sending mode=LIVE must get 403."""
        # Ensure global gates would pass (allow_live_trading=True)
        gs = SystemGlobalSettings.get_settings()
        gs.allow_live_trading = True
        gs.save(update_fields=['allow_live_trading'])
        # User profile is PAPER (set in setUp), account is not research_only
        self.assertEqual(self.profile.trading_mode, 'PAPER')
        self.assertFalse(self.account.research_only)

        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id,
            'symbol': 'BTC/USDT:USDT', 'side': 'LONG', 'mode': 'LIVE',
            'entry_price': '100.00', 'stop_loss': '95.00', 'size_usd': '100.00',
        })
        self.assertEqual(response.status_code, 403)
        mock_open_position.assert_not_called()
        self.assertEqual(Position.objects.count(), 0)

    @patch('apps.execution.services.ExecutionEngine.open_position')
    def test_nonstaff_take_signal_mode_live_forbidden(self, mock_open_position):
        """H-01b: non-staff take_signal with mode=LIVE must get 403, proposal stays PENDING."""
        gs = SystemGlobalSettings.get_settings()
        gs.allow_live_trading = True
        gs.save(update_fields=['allow_live_trading'])
        proposal = self._proposal(mode='PAPER')

        response = self._action({
            'action': 'take_signal', 'account_id': self.account.id,
            'proposal_id': proposal.id, 'mode': 'LIVE',
        })
        self.assertEqual(response.status_code, 403)
        mock_open_position.assert_not_called()
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'PENDING')
        self.assertEqual(Position.objects.count(), 0)

    def test_nonstaff_update_settings_risk_forbidden_balance_only_works(self):
        """H-02c: non-staff max_risk_per_trade_pct → 403; balance-only works; staff risk works."""
        original_risk = RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct

        # Non-staff with max_risk_per_trade_pct → 403
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'max_risk_per_trade_pct': '2.0',
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, original_risk,
        )

        # Non-staff balance-only update still works
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'balance_usdt': '3000.00',
        })
        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, Decimal('3000.00'))
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, original_risk,
        )

        # Staff risk update works
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        response = self._action({
            'action': 'update_settings', 'account_id': self.account.id,
            'max_risk_per_trade_pct': '2.0',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, Decimal('2.00'),
        )

    def test_second_nonstaff_user_cannot_change_global_risk(self):
        """H-02d: second non-staff user cannot change global policy via own account."""
        original_risk = RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct

        # Create second non-staff user with own account
        other = User.objects.create_user(username='other2', password='secret')
        UserTradingProfile.objects.create(user=other, trading_mode='PAPER')
        other_account = ExchangeAccount.objects.create(
            user=other, name='Other2', exchange_id='binance',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        self.client.force_login(other)

        response = self._action({
            'action': 'update_settings', 'account_id': other_account.id,
            'max_risk_per_trade_pct': '5.0',
        })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, original_risk,
        )

    @patch('apps.execution.services.ExecutionEngine.open_position')
    def test_research_only_account_cannot_open_live(self, mock_open_position):
        """H-01e: research_only account cannot open LIVE even with all other gates passing."""
        # Set up: staff user, LIVE profile, allow_live_trading=True, but account is research_only
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.profile.trading_mode = 'LIVE'
        self.profile.save(update_fields=['trading_mode'])
        self.account.research_only = True
        self.account.save(update_fields=['research_only'])
        gs = SystemGlobalSettings.get_settings()
        gs.allow_live_trading = True
        gs.save(update_fields=['allow_live_trading'])

        response = self._action({
            'action': 'open_trade', 'account_id': self.account.id,
            'symbol': 'BTC/USDT:USDT', 'side': 'LONG', 'mode': 'LIVE',
            'entry_price': '100.00', 'stop_loss': '95.00', 'size_usd': '100.00',
        })
        self.assertEqual(response.status_code, 403)
        self.assertIn('research_only', response.json()['error'])
        mock_open_position.assert_not_called()
        self.assertEqual(Position.objects.count(), 0)

    # ---------- 10. Cross-user isolation ----------

    def test_cross_user_isolation(self):
        proposal = self._proposal()
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', side='LONG', status='OPEN',
            entry_price=Decimal('100.00'), current_price=Decimal('100.00'), size=Decimal('3.00'),
            stop_loss_price=Decimal('95.00'), initial_stop_price=Decimal('95.00'),
        )
        other = User.objects.create_user(username='other', password='secret')
        UserTradingProfile.objects.create(user=other, trading_mode='PAPER')
        other_account = ExchangeAccount.objects.create(
            user=other, name='Other', exchange_id='binance',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        other_pair = TradingPair.objects.create(
            exchange=other_account, symbol='BTC/USDT:USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        self.client.force_login(other)

        response = self._action({
            'action': 'take_signal', 'account_id': other_account.id, 'proposal_id': proposal.id,
        })
        self.assertEqual(response.status_code, 404)
        response = self._action({
            'action': 'skip_signal', 'account_id': other_account.id, 'proposal_id': proposal.id,
        })
        self.assertEqual(response.status_code, 404)
        response = self._action({
            'action': 'close_position', 'account_id': other_account.id, 'position_id': pos.id,
        })
        self.assertEqual(response.status_code, 404)

        proposal.refresh_from_db()
        pos.refresh_from_db()
        self.assertEqual(proposal.status, 'PENDING')
        self.assertEqual(pos.status, 'OPEN')

        response = self._post('/api/terminal/watchlist/', {
            'action': 'remove', 'account_id': other_account.id, 'symbol': 'BTC/USDT:USDT',
        })
        self.assertEqual(response.status_code, 200)
        self.pair.refresh_from_db()
        other_pair.refresh_from_db()
        self.assertTrue(self.pair.is_active)  # user B cannot deactivate user A's pair
        self.assertFalse(other_pair.is_active)

        response = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['account']['id'], other_account.id)

    def test_terminal_rail_has_my_tickers_select(self):
        UserTradingProfile.objects.update_or_create(
            user=self.user, defaults={'has_completed_onboarding': True},
        )
        resp = self.client.get(f'/terminal/?account_id={self.account.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="myTickersSelect"')
        self.assertContains(resp, 'Мои тикеры')

    def test_terminal_bootstrap_lists_all_active_pairs_for_my_tickers(self):
        second = TradingPair.objects.create(
            symbol='ETH/USDT:USDT',
            exchange=self.account,
            base_asset='ETH',
            quote_asset='USDT',
            is_active=True,
        )
        inactive = TradingPair.objects.create(
            symbol='SOL/USDT:USDT',
            exchange=self.account,
            base_asset='SOL',
            quote_asset='USDT',
            is_active=False,
        )
        data = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}').json()
        symbols = [row['symbol'] for row in data['watchlist']]
        self.assertIn(self.pair.symbol, symbols)
        self.assertIn(second.symbol, symbols)
        self.assertNotIn(inactive.symbol, symbols)

    def test_saas_shell_pages_render_cleanly(self):
        UserTradingProfile.objects.update_or_create(
            user=self.user, defaults={'has_completed_onboarding': True},
        )
        root_resp = self.client.get('/')
        self.assertEqual(root_resp.status_code, 200)
        self.assertContains(root_resp, 'saas-sidebar')
        self.assertContains(root_resp, 'sidebar-collapsed')
        self.assertContains(root_resp, 'terminal-config')

        for path in ('/overview/', '/signals/', '/carry/', '/research/', '/profile/settings/'):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"{path} failed with {resp.status_code}")
            self.assertContains(resp, 'saas-sidebar')
            self.assertContains(resp, 'nautilus-ds.css')

    def test_warm_terminal_bootstrap_reads_4h_snapshot_with_zero_evals_zero_per_pair_market_queries_and_no_rotation(self):
        eff_mode = RadarSnapshotService.effective_strategy_mode()
        snap = RadarSnapshot.objects.create(
            account=self.account,
            pair=self.pair,
            strategy_mode=eff_mode,
            action='HOLD',
            timeframe='1h',
            mark_price=Decimal('91234.50'),
            funding_rate=0.0001,
            change_24h_pct=-4.2,
            volume_24h_usd=5000000.0,
            open_interest_usd=2500000.0,
            has_candles=True,
            scan_payload={
                'action': 'HOLD',
                'timeframe': '1h',
                'evals_by_tf': {
                    '4h': {
                        'action': 'SHORT',
                        'timeframe': '4h',
                        'metrics': {
                            'bull_supertrends': 0,
                            'bear_supertrends': 3,
                        },
                    },
                },
            },
        )
        RadarSnapshot.objects.filter(pk=snap.pk).update(
            computed_at=timezone.now() - timedelta(minutes=20),
        )

        with patch('apps.strategies.resolver.evaluate_active_strategy') as mock_eval_1, \
             patch('apps.strategies.resolver.evaluate_active_strategy_multitf') as mock_eval_mtf, \
             patch('apps.strategies.snapshots.evaluate_active_strategy_multitf') as mock_eval_snap, \
             patch('apps.market_data.bootstrap_pool.get_pair_market_snapshot') as mock_mkt_snap, \
             patch('apps.market_data.tasks.rotate_stale_proposals') as mock_rotate:
            resp = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}')

        self.assertEqual(resp.status_code, 200)
        mock_eval_1.assert_not_called()
        mock_eval_mtf.assert_not_called()
        mock_eval_snap.assert_not_called()
        mock_mkt_snap.assert_not_called()
        mock_rotate.assert_not_called()

        data = resp.json()
        self.assertTrue(data['snapshots_stale'])
        self.assertGreaterEqual(data['snapshots_age_minutes'], 15.0)
        btc_item = next(row for row in data['watchlist'] if row['symbol'] == 'BTC/USDT:USDT')
        self.assertEqual(btc_item['action'], 'SHORT')
        self.assertEqual(btc_item['bull_supertrends'], 0)
        self.assertEqual(btc_item['bear_supertrends'], 3)
        self.assertEqual(btc_item['change_24h_pct'], -4.2)

    def test_terminal_template_exposes_stale_snapshot_hook_and_updated_js_cachebuster(self):
        TradingPair.objects.create(
            exchange=self.account, symbol='0G/USDT', base_asset='0G',
            quote_asset='USDT', min_notional=Decimal('5.0'), is_active=True,
        )
        page = self.client.get(f'/terminal/?account_id={self.account.id}')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="radarStaleBadge"')
        self.assertContains(page, 'terminal/app.js?v=20261230d')
        self.assertContains(page, '"symbol": "BTC/USDT:USDT"')
        self.assertContains(page, 'class="rail-filter-btn active" data-action="set-watch-filter" data-filter="favorites"')

        js_text = Path(settings.BASE_DIR, 'static', 'js', 'terminal', 'app.js').read_text(encoding='utf-8')
        self.assertIn('snapshots_stale', js_text)
        self.assertIn('start_dev.ps1', js_text)

    def test_watchlist_remove_invalidates_snapshots_and_strategy_mode_change_invalidates_rows(self):
        sol = TradingPair.objects.create(
            exchange=self.account, symbol='SOL/USDT:USDT', base_asset='SOL',
            quote_asset='USDT', min_notional=Decimal('5.0'), is_active=True,
        )
        RadarSnapshot.objects.create(
            account=self.account, pair=sol, strategy_mode='AUTO', action='LONG', timeframe='4h',
        )
        RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode='AUTO', action='HOLD', timeframe='4h',
        )

        # Removing pair from watchlist invalidates its snapshots so it cannot poison freshness
        rem_resp = self._post('/api/terminal/watchlist/', {
            'action': 'remove', 'account_id': self.account.id, 'symbol': 'SOL/USDT:USDT',
        })
        self.assertEqual(rem_resp.status_code, 200)
        self.assertFalse(RadarSnapshot.objects.filter(account=self.account, pair=sol).exists())
        self.assertTrue(RadarSnapshot.objects.filter(account=self.account, pair=self.pair).exists())

        # Switching strategy_mode via terminal update_settings invalidates stale snapshots
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'AUTO'
        gs.save(update_fields=['strategy_mode'])
        RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode='TRIPLE_SUPERTREND', action='SHORT', timeframe='4h',
        )

        upd_resp = self._action({
            'action': 'update_settings',
            'account_id': self.account.id,
            'strategy_mode': 'TRIPLE_SUPERTREND',
        })
        self.assertEqual(upd_resp.status_code, 200)
        self.assertFalse(RadarSnapshot.objects.filter(account=self.account).exists())
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='TRIPLE_SUPERTREND').exists())

    def test_terminal_chart_returns_more_than_500_bars_when_available(self):
        from apps.market_data.indicators import closed_candle_cutoff

        cutoff = closed_candle_cutoff('1h')
        Candle.objects.filter(pair=self.pair, timeframe='1h').delete()
        rows = [
            Candle(
                pair=self.pair,
                timeframe='1h',
                timestamp=cutoff - timedelta(hours=600 - idx),
                open=Decimal('50000'),
                high=Decimal('50100'),
                low=Decimal('49900'),
                close=Decimal('50050'),
                volume=Decimal('10'),
            )
            for idx in range(600)
        ]
        Candle.objects.bulk_create(rows)
        resp = self.client.get(
            f'/api/terminal/chart/?account_id={self.account.id}&symbol={self.pair.symbol}&timeframe=1h&fetch=0&indicators=alts_strategy'
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertGreaterEqual(len(data['candles']), 600)
        self.assertEqual(data['bars_count'], len(data['candles']))


class H03PostgresConcurrencyTests(TransactionTestCase):
    """Real 2-thread PostgreSQL proof for H-03 select_for_update serialization."""

    def _fixture_teardown(self):
        # PostgreSQL triggers on StrategyReturnObservation forbid TRUNCATE during flush.
        pass

    def test_concurrent_live_open_serialized_by_account_lock(self):
        import threading
        from unittest import SkipTest
        from unittest.mock import MagicMock, patch
        from django.db import connection
        from apps.accounts.models import SystemGlobalSettings
        from apps.execution.models import Order, Position
        from apps.execution.services import ExecutionEngine
        from apps.risk.models import RiskSettings

        if connection.vendor != 'postgresql':
            raise SkipTest('PostgreSQL row locking required for H-03 concurrency proof')

        user = User.objects.create_user(username='h03_pg_user', password='x', is_staff=True)
        account = ExchangeAccount.objects.create(
            user=user,
            name='H03 Testnet',
            exchange_id='bybit',
            api_key='test-key',
            api_secret='test-secret',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
            is_active=True,
            research_only=False,
        )
        pair = TradingPair.objects.create(
            exchange=account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        risk = RiskSettings.objects.create(
            is_active=True,
            max_risk_per_trade_pct=Decimal('2'),
            max_open_positions=1,
            max_position_pct=Decimal('50'),
            max_gross_exposure_pct=Decimal('100'),
        )
        gs = SystemGlobalSettings.objects.create(
            allow_live_trading=True,
            execution_mode='MANUAL',
        )

        mock_gw = MagicMock()
        mock_gw.amount_to_precision.return_value = Decimal('1.00')
        mock_gw.price_to_precision.return_value = Decimal('95.00')
        mock_gw.open_market_order.return_value = {
            'order_id': 'ex-ord-1',
            'price': Decimal('100.0'),
            'filled': Decimal('1.0'),
            'fee': Decimal('0.05'),
            'raw': {'id': 'ex-ord-1', 'status': 'closed'},
        }
        mock_gw.place_stop_order.return_value = {'id': 'ex-sl-1', 'price': Decimal('95.00')}

        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker():
            connection.close()
            try:
                barrier.wait(timeout=10)
                pos = ExecutionEngine._open_live(
                    account=account,
                    pair=pair,
                    side='LONG',
                    size_usd=Decimal('100'),
                    entry_price=Decimal('100'),
                    stop_loss_price=Decimal('95'),
                    take_profit_price=None,
                )
                with lock:
                    outcomes.append(('ok', pos.pk))
            except Exception as exc:
                with lock:
                    outcomes.append(('err', type(exc).__name__, str(exc)))
            finally:
                connection.close()

        try:
            with patch('apps.execution.services.ExchangeGateway', return_value=mock_gw):
                t1 = threading.Thread(target=worker)
                t2 = threading.Thread(target=worker)
                t1.start()
                t2.start()
                t1.join(timeout=20)
                t2.join(timeout=20)

            ok_runs = [o for o in outcomes if o[0] == 'ok']
            err_runs = [o for o in outcomes if o[0] == 'err']
            self.assertEqual(len(ok_runs), 1, f'Expected exactly 1 winner, got {outcomes}')
            self.assertEqual(len(err_runs), 1, f'Expected exactly 1 blocked thread, got {outcomes}')
            self.assertEqual(Position.objects.filter(account=account, status='OPEN').count(), 1)
            self.assertEqual(Order.objects.filter(account=account, side='LONG').count(), 1)
        finally:
            Order.objects.filter(account=account).delete()
            Position.objects.filter(account=account).delete()
            pair.delete()
            account.delete()
            risk.delete()
            gs.delete()
            user.delete()

