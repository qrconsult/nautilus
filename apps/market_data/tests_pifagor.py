from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal
from apps.execution.services import ExecutionEngine
from apps.market_data.indicators import (
    ALLOWED_INDICATORS,
    _alts_strategy_bands,
    _safety_trade_bands,
    _trader_01_bands,
    compute_chart_payload,
    compute_dca_pifagor,
    compute_dca_pifagor_stub,
    compute_pifagor_snapshot,
)
from apps.market_data.models import Candle
from apps.market_data.tasks import _create_manual_signal_proposal
from apps.risk.services import RiskManager
from apps.strategies.backtest import Bar, _sma, _vwma
from apps.strategies.models import RadarSnapshot
from apps.strategies.snapshots import RadarSnapshotService
from apps.strategies.studio import (
    ALL_MODE_PRESET_IDS,
    StrategyStudioService,
    config_hash,
)


class PifagorIndicatorMathTests(SimpleTestCase):
    def test_vwma_weights_by_volume_and_has_no_lookahead(self):
        t0 = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        bars = [
            Bar(t0, 10, 10, 10, 10.0, 1.0),
            Bar(t0 + timedelta(days=1), 20, 20, 20, 20.0, 3.0),
            Bar(t0 + timedelta(days=2), 30, 30, 30, 30.0, 6.0),
        ]
        vwma2 = _vwma(bars, 2)
        self.assertIsNone(vwma2[0])
        self.assertAlmostEqual(vwma2[1], (10.0 * 1.0 + 20.0 * 3.0) / 4.0, places=6)
        self.assertAlmostEqual(vwma2[2], (20.0 * 3.0 + 30.0 * 6.0) / 9.0, places=6)

    def test_alts_safety_trader01_and_dca_stub_math(self):
        t0 = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        bars = [
            Bar(t0 + timedelta(days=i), 100.0, 101.0, 99.0, 100.0, 10.0)
            for i in range(95)
        ]
        closes = [b.close for b in bars]

        base, upper, lower = _alts_strategy_bands(bars, period=89, upper_discount_pct=50.0, fib_ratio=1.618)
        self.assertAlmostEqual(base[-1], 100.0, places=6)
        self.assertAlmostEqual(upper[-1], 50.0, places=6)
        self.assertAlmostEqual(lower[-1], 50.0 * (1.0 - 1.0 / 1.618), places=6)

        st = _safety_trade_bands(closes, period=12)
        self.assertAlmostEqual(st['mid'][-1], 100.0, places=6)
        self.assertAlmostEqual(st['short_1'][-1], 113.0, places=6)
        self.assertAlmostEqual(st['short_2'][-1], 127.0, places=6)
        self.assertAlmostEqual(st['long_1'][-1], 91.0, places=6)
        self.assertAlmostEqual(st['long_2'][-1], 81.0, places=6)

        t01 = _trader_01_bands(bars, period=40)
        self.assertAlmostEqual(t01['mid'][-1], 100.0, places=6)
        self.assertAlmostEqual(t01['upper_1'][-1], 141.4, places=6)
        self.assertAlmostEqual(t01['upper_2'][-1], 188.6, places=6)
        self.assertAlmostEqual(t01['lower_1'][-1], 100.0 / 1.414, places=6)
        self.assertAlmostEqual(t01['lower_2'][-1], 100.0 / 1.886, places=6)

        stub = compute_dca_pifagor_stub(bars)
        self.assertEqual(stub['threshold'], 10)
        self.assertEqual(stub['total'], 15)
        self.assertFalse(stub['triggered'])
        self.assertEqual(stub['status'], 'STUB_AWAITING_ONCHAIN')
        self.assertEqual(len(stub['metrics']), 15)


class PifagorIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='pif_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'),
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=self.account,
            base_asset='BTC',
            quote_asset='USDT',
            min_notional=Decimal('5'),
            is_active=True,
        )
        now = datetime(2026, 12, 7, 12, 0, tzinfo=dt_timezone.utc)
        self.now = now
        start = now - timedelta(days=110)
        rows = []
        for i in range(111):
            ts = start + timedelta(days=i)
            # Last closed bar (day 109, 2026-12-06 12:00 <= cutoff 2026-12-06 00:00? Wait: daily candles align at 00:00!)
            ts = datetime(ts.year, ts.month, ts.day, 0, 0, tzinfo=dt_timezone.utc)
            close = 100.0
            if i == 109:
                close = 78.0  # Closed bar inside Safety Trade -19% zone & below SMA12
            elif i == 110:
                close = 999.0  # Unclosed today bar: must NEVER leak into cutoff calculations
            rows.append(Candle(
                pair=self.pair,
                timeframe='1d',
                timestamp=ts,
                open=Decimal('100'),
                high=Decimal(str(max(100.0, close))),
                low=Decimal(str(min(100.0, close))),
                close=Decimal(str(close)),
                volume=Decimal('50'),
            ))
        Candle.objects.bulk_create(rows)

    def test_closed_candle_cutoff_excludes_forming_daily_bar(self):
        payload = compute_chart_payload(
            self.pair,
            timeframe='1d',
            indicator_keys=('alts_strategy', 'safety_trade', 'trader_01', 'dca_pifagor'),
            limit=150,
            fetch_if_missing=False,
            now=self.now,
        )
        closes = [c['close'] for c in payload['candles']]
        self.assertNotIn(999.0, closes)
        self.assertEqual(closes[-1], 78.0)
        for key in (
            'alts_vwma', 'alts_upper', 'alts_lower',
            'st_sma12', 'st_short1', 'st_short2', 'st_long1', 'st_long2',
            't01_vwma', 't01_u1', 't01_u2', 't01_l1', 't01_l2',
        ):
            self.assertIn(key, payload['overlays'])
            self.assertTrue(payload['overlays'][key])
        self.assertEqual(payload['dca_pifagor']['total'], 15)
        self.assertGreaterEqual(payload['dca_pifagor']['available_metrics'], 2)
        self.assertIn(payload['dca_pifagor']['status'], ('PARTIAL', 'LIVE'))

    def test_studio_presets_hash_stability_and_safety_trade_tp_and_flags(self):
        base_cfg = {
            'id': 'legacy_custom',
            'name': 'Legacy',
            'timeframe': '4h',
            'min_votes': 2,
            'rules': {'ema_trend': {'enabled': True, 'period': 200}},
        }
        with_defaults = {
            **base_cfg,
            'rules': {
                **base_cfg['rules'],
                'alts_vwma': {'enabled': False, 'period': 89, 'upper_discount_pct': 50.0, 'fib_ratio': 1.618},
                'safety_trade': {'enabled': False, 'period': 12, 'long_1_pct': 9.0, 'long_2_pct': 19.0, 'short_1_pct': 13.0, 'short_2_pct': 27.0},
                'trader_01': {'enabled': False, 'period': 40, 'upper_1_mult': 1.414, 'upper_2_mult': 1.886},
                'dca_pifagor': {'enabled': False, 'min_score': 10},
            },
        }
        self.assertEqual(config_hash(base_cfg), config_hash(with_defaults))

        listed_ids = {s['id'] for s in StrategyStudioService.list_strategies()}
        self.assertTrue({'preset_pifagor_alts', 'preset_pifagor_safety_trade', 'preset_pifagor_trader01'}.issubset(listed_ids))
        self.assertEqual(len(ALL_MODE_PRESET_IDS), 5)

        active, target_mode = StrategyStudioService.activate_and_sync('preset_pifagor_safety_trade')
        self.assertEqual(target_mode, 'STUDIO_ACTIVE')
        with patch('apps.strategies.studio.closed_candle_cutoff', return_value=self.now - timedelta(days=1)):
            live = StrategyStudioService.evaluate_live(active, self.pair)
        self.assertEqual(live['action'], 'LONG')
        self.assertTrue(live['require_reduce_only_stop'])
        self.assertFalse(live['enforce_arbiter_veto'])
        self.assertIsNotNone(live['take_profit'])
        self.assertAlmostEqual(live['take_profit'], live['metrics']['safety_sma12'], places=4)
        self.assertLess(live['stop_loss'], live['entry_price'])

    def test_radar_snapshot_stores_pifagor_payload(self):
        with patch('apps.market_data.indicators.closed_candle_cutoff', return_value=self.now - timedelta(days=1)):
            pif_snap = compute_pifagor_snapshot(self.pair, timeframe='1d', now=self.now)
        self.assertEqual(pif_snap['safety_trade']['zone'], 'BUY_2')
        self.assertGreaterEqual(pif_snap['dca_pifagor']['available_metrics'], 2)
        self.assertIn(pif_snap['dca_pifagor']['status'], ('PARTIAL', 'LIVE'))

        RadarSnapshotService.refresh_for_account(
            self.account,
            pairs=[self.pair],
            strategy_modes=['AUTO'],
        )
        snap = RadarSnapshot.objects.get(account=self.account, pair=self.pair, strategy_mode='AUTO')
        self.assertIn('pifagor', snap.scan_payload)
        self.assertIn('alts_strategy', snap.scan_payload['pifagor'])
        self.assertIn('dca_pifagor', snap.scan_payload['pifagor'])

    def test_arbiter_veto_blocks_alts_proposal_and_reduce50_halves_size(self):
        alts_signal = {
            'pair': self.pair.symbol,
            'action': 'LONG',
            'strategy': 'preset_pifagor_alts',
            'strategy_label': 'ALTS Strategy',
            'timeframe': '1d',
            'signal_at': '2026-12-06T00:00:00+00:00',
            'entry_price': 40.0,
            'stop_loss': 34.0,
            'take_profit': 58.0,
            'enforce_arbiter_veto': True,
            'require_reduce_only_stop': False,
        }
        with patch('apps.market_data.tasks.SignalArbiter.evaluate', return_value={'verdict': 'VETO', 'reasons': ['Macro risk']}):
            prop, size_usd, qty = _create_manual_signal_proposal(self.account, self.pair, alts_signal)
        self.assertIsNone(prop)
        self.assertEqual(TradeProposal.objects.count(), 0)

        with patch('apps.market_data.tasks.SignalArbiter.evaluate', return_value={'verdict': 'APPROVE', 'reasons': []}):
            prop_full, size_full, _ = _create_manual_signal_proposal(self.account, self.pair, alts_signal)
        self.assertIsNotNone(prop_full)
        prop_full.delete()

        with patch('apps.market_data.tasks.SignalArbiter.evaluate', return_value={'verdict': 'REDUCE_50', 'reasons': ['RISK_OFF']}):
            prop_half, size_half, _ = _create_manual_signal_proposal(self.account, self.pair, alts_signal)
        self.assertIsNotNone(prop_half)
        self.assertAlmostEqual(float(size_half), float(size_full) * 0.5, places=1)
        self.assertTrue(prop_half.signal.get('enforce_arbiter_veto'))

    def test_risk_manager_and_live_execution_enforce_reduce_only_stop(self):
        ok, msg = RiskManager.validate_new_position(
            self.account,
            self.pair,
            'LONG',
            Decimal('100'),
            entry_price=Decimal('100'),
            stop_price=Decimal('75'),
            require_reduce_only_stop=True,
            mode='LIVE',
        )
        self.assertFalse(ok)
        self.assertIn('reduceOnly', msg)

        self.account.api_key = 'test-key'
        self.account.api_secret = 'test-secret'
        self.account.save()

        mock_gw = MagicMock()
        mock_gw.amount_to_precision.return_value = Decimal('1')
        mock_gw.price_to_precision.return_value = Decimal('98')
        mock_gw.fetch_balance_usdt.return_value = Decimal('5000')
        mock_gw.open_market_order.return_value = {
            'id': 'ord1', 'filled': Decimal('1'), 'price': Decimal('100'), 'fee': Decimal('0.05'),
        }
        mock_gw.place_stop_order.return_value = {'id': 'stop1'}

        with patch('apps.execution.services.ExchangeGateway', return_value=mock_gw):
            pos = ExecutionEngine.open_position(
                account=self.account,
                pair=self.pair,
                side='LONG',
                size_usd=Decimal('100'),
                entry_price=Decimal('100'),
                stop_loss_price=Decimal('98'),
                take_profit_price=Decimal('105'),
                mode='LIVE',
                strategy_name='preset_pifagor_safety_trade',
                require_reduce_only_stop=True,
            )
        self.assertEqual(pos.mode, 'LIVE')
        mock_gw.place_stop_order.assert_called_once()

    def test_terminal_preferences_and_chart_api_expose_pifagor_indicators(self):
        for key in ('alts_strategy', 'safety_trade', 'trader_01', 'dca_pifagor'):
            self.assertIn(key, ALLOWED_INDICATORS)
            self.assertIn(key, UserTradingProfile.ALLOWED_TERMINAL_INDICATORS)

        profile = UserTradingProfile.objects.create(
            user=self.user,
            terminal_preferences={'indicators': ['alts_strategy', 'safety_trade', 'trader_01', 'dca_pifagor']},
        )
        self.assertEqual(
            profile.get_terminal_preferences()['indicators'],
            ['alts_strategy', 'safety_trade', 'trader_01', 'dca_pifagor'],
        )

        self.client.force_login(self.user)
        with patch('apps.market_data.indicators.closed_candle_cutoff', return_value=self.now - timedelta(days=1)):
            resp = self.client.get(
                reverse('api_terminal_chart'),
                {
                    'account_id': self.account.id,
                    'symbol': self.pair.symbol,
                    'timeframe': '1d',
                    'indicators': 'alts_strategy,safety_trade,trader_01,dca_pifagor',
                    'fetch': '0',
                },
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertIn('alts_vwma', data['overlays'])
        self.assertIn('st_sma12', data['overlays'])
        self.assertIn('t01_vwma', data['overlays'])
        self.assertGreaterEqual(data['dca_pifagor']['available_metrics'], 2)
        self.assertIn(data['dca_pifagor']['status'], ('PARTIAL', 'LIVE'))

    def test_dca_pifagor_all_15_metrics_scoring_and_disk_cache(self):
        import tempfile
        from pathlib import Path
        from apps.market_data import onchain_dca

        t0 = datetime(2022, 1, 1, tzinfo=dt_timezone.utc)
        # 1500 daily bars dipping sharply from 100 down to 35 so price bottom metrics trigger
        bars = []
        for i in range(1500):
            if i < 1420:
                px = 100.0
            else:
                px = max(35.0, 100.0 - (i - 1419) * 0.85)
            bars.append(Bar(t0 + timedelta(days=i), px, px + 1.0, px - 1.0, px, 100.0))

        full_onchain = {
            'updated_at': datetime.now(dt_timezone.utc).isoformat(),
            'asset': 'BTC',
            'metrics': {
                'sopr': {'value': 0.96, 'as_of': '2026-12-06', 'delayed': True, 'source': 'BGeometrics'},
                'puell_multiple': {'value': 0.45, 'as_of': '2026-12-06', 'delayed': False, 'source': 'CoinMetrics v4'},
                'mvrv_z': {'value': 0.05, 'as_of': '2026-12-06', 'delayed': True, 'source': 'BGeometrics'},
                'nupl': {'value': -0.05, 'as_of': '2026-12-06', 'delayed': True, 'source': 'BGeometrics'},
                'reserve_risk': {'value': 0.0008, 'as_of': '2026-12-06', 'delayed': False, 'source': 'BGeometrics'},
                'rhodl_ratio': {'value': 250.0, 'as_of': '2026-12-06', 'delayed': False, 'source': 'BGeometrics'},
                'thermocap_multiple': {'value': 3.2, 'as_of': '2026-12-06', 'delayed': False, 'source': 'BGeometrics'},
                'lth_sopr': {'value': 0.88, 'as_of': '2026-12-06', 'delayed': True, 'source': 'BGeometrics'},
                'exchange_netflow': {'value': -12000000.0, 'as_of': '2026-12-06', 'delayed': False, 'source': 'CoinMetrics v4'},
                'hash_ribbons': {'value': 0.95, 'triggered': True, 'as_of': '2026-12-06', 'delayed': False, 'source': 'CoinMetrics v4'},
            },
        }
        res = compute_dca_pifagor(daily_bars=bars, onchain_snapshot=full_onchain)
        self.assertEqual(res['available_metrics'], 15)
        self.assertEqual(res['status'], 'LIVE')
        self.assertTrue(res['ready'])
        self.assertGreaterEqual(res['score'], 10)
        self.assertTrue(res['triggered'])
        self.assertEqual(res['pending_onchain_metrics'], [])

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / 'dca_pifagor_onchain.json'
            with patch('apps.market_data.onchain_dca._cache_path', return_value=cache_file), \
                 patch('apps.market_data.onchain_dca.fetch_coinmetrics_v4_btc', return_value={
                     'exchange_netflow': full_onchain['metrics']['exchange_netflow'],
                     'hash_ribbons': full_onchain['metrics']['hash_ribbons'],
                 }), \
                 patch('apps.market_data.onchain_dca.fetch_bgeometrics_btc', return_value={
                     'mvrv_z': full_onchain['metrics']['mvrv_z'],
                     'sopr': full_onchain['metrics']['sopr'],
                 }):
                onchain_dca._mem_cache = None
                onchain_dca._mem_loaded_at = 0.0
                saved = onchain_dca.refresh_onchain_snapshot(force=True)
                self.assertTrue(cache_file.exists())
                self.assertIn('exchange_netflow', saved['metrics'])
                onchain_dca._mem_cache = None
                onchain_dca._mem_loaded_at = 0.0
                loaded = onchain_dca.load_cached_onchain_snapshot(trigger_async_refresh=False)
                self.assertEqual(loaded['metrics']['mvrv_z']['value'], 0.05)
