from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command, CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Order, SignalIdea, SignalReview, TradeProposal
from apps.execution.signal_review import review_snapshot
from apps.market_data.management.commands import check_data, sync_history
from apps.market_data.models import Candle, DerivativesMetric
from apps.market_data.quality import DataQualityChecker, fetch_latest_metric
from apps.market_data.services import CryptoCollector
from apps.market_data.study import collect_study
from apps.market_data.tasks import run_market_data_scheduler
from apps.strategies.models import RadarSnapshot
from scheduler_safety.tests.isolation_guard import (
    reset_scheduler_env,
    restore_scheduler_env,
    snapshot_scheduler_env,
)


class StudyTests(TestCase):
    now = datetime(2026, 12, 22, 12, 7, tzinfo=timezone.utc)

    def setUp(self):
        # Match pytest conftest env reset: run_market_data_scheduler is called
        # directly in these tests and fails closed under the local .env lease.
        self._scheduler_env = snapshot_scheduler_env()
        reset_scheduler_env(allow_unguarded=True)
        self.addCleanup(restore_scheduler_env, self._scheduler_env)
        self.account = ExchangeAccount.objects.create(pk=1, name='Study', exchange_id='bybit')
        self.pair = TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT:USDT')
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.execution_mode = 'SIGNALS'
        self.settings.strategy_mode = 'WATCHLIST'
        self.settings.save()

    def bars(self, symbol, timeframe, since, limit, params):
        step = {'5m': 300, '15m': 900, '1h': 3600, '4h': 14400}[timeframe] * 1000
        self.assertLessEqual(limit, 1000)
        self.assertEqual(params['end'], since + step * limit - 1)
        latest = int(self.now.timestamp() * 1000) // step * step - step
        self.assertLessEqual(params['end'], latest + step - 1)
        # Flat bearish bars, then a break through all three bands and the channel.
        return [[stamp, 100, 108, 99, 107, 5] if (
            stamp == latest and timeframe in ('1h', '4h') and symbol == self.pair.symbol
        ) else [stamp, 100, 101, 99, 99.5, 5] for stamp in range(since, params['end'], step)]

    def public_client(self):
        public = Mock()
        public.get_market.return_value = {'linear': True, 'swap': True, 'settle': 'USDT'}
        public.exchange.fetch_ohlcv.side_effect = self.bars
        public.exchange.publicGetV5MarketTickers.side_effect = self.ticker
        return public

    def ticker(self, params):
        symbol = params['symbol']
        self.assertEqual(params['category'], 'linear')
        self.assertIn(symbol, ('BTCUSDT', 'ETHUSDT'))
        row = {'symbol': symbol, 'markPrice': '107.25' if symbol == 'BTCUSDT' else '99.5',
               'fundingRate': '-0.0001'}
        return {'retCode': '0', 'time': str(int(self.now.timestamp() * 1000) - 500),
                'result': {'category': 'linear', 'list': [row]}}

    @patch('django.utils.timezone.now', return_value=now)
    def test_study_uses_only_transient_bybit_ticker_for_quality_and_both_plans(self, clock):
        public = self.public_client()
        factory = Mock(return_value=public)
        stored = DerivativesMetric.objects.create(pair=self.pair, timestamp=self.now,
                                                  mark_price=500, funding_rate=0.05, open_interest=1)
        for age in (0, 24):
            stored.timestamp = self.now - timedelta(hours=age)
            stored.save()
            SignalIdea.objects.all().delete()
            collect_study(self.account, [self.pair], self.settings, factory)
            self.assertEqual(SignalIdea.objects.count(), 4)
            for idea in SignalIdea.objects.all():
                self.assertEqual(idea.signal['entry_price'], 107.25)
                self.assertEqual(idea.signal['metrics']['funding_rate_pct'], -0.01)
            self.assertEqual(fetch_latest_metric(self.pair).mark_price, 500)
            self.assertEqual(DerivativesMetric.objects.count(), 1)

        SignalIdea.objects.all().delete()
        public.exchange.publicGetV5MarketTickers.side_effect = OSError('offline')
        collect_study(self.account, [self.pair], self.settings, factory)
        self.assertFalse(SignalIdea.objects.exists())
        self.assertEqual(RadarSnapshot.objects.get(pair=self.pair).scan_payload['links'], [])

    @patch('django.utils.timezone.now', return_value=now)
    @patch('apps.market_data.study.reconcile')
    @patch('apps.market_data.study._observe')
    def test_invalid_bybit_ticker_blocks_observation(self, observe, reconcile, clock):
        public = self.public_client()
        ticker = public.exchange.publicGetV5MarketTickers
        ticker.side_effect = None
        for field, value in [('time', None), ('time', int(self.now.timestamp()*1000) + 1),
                             ('time', int(self.now.timestamp()*1000) - 61000), ('retCode', '10016'),
                             ('category', 'inverse'), ('symbol', 'ETHUSDT'), ('markPrice', '0'),
                             ('markPrice', 'NaN'), ('fundingRate', 'Infinity'), ('fundingRate', None)]:
            with self.subTest(field=field, value=value):
                payload = self.ticker({'category': 'linear', 'symbol': 'BTCUSDT'})
                result = payload['result']
                target = payload if field in payload else result if field in result else result['list'][0]
                if value is None:
                    del target[field]
                else:
                    target[field] = value
                ticker.return_value = payload
                collect_study(self.account, [self.pair], self.settings, Mock(return_value=public))
                observe.assert_not_called()

    def test_five_minute_history_and_closed_quality(self):
        self.assertIn('5m', dict(Candle.TIMEFRAME_CHOICES))
        self.assertEqual(CryptoCollector.TIMEFRAME_MS['5m'], 300000)
        for module in (check_data, sync_history):
            parser = module.Command().create_parser('manage.py', 'test')
            self.assertEqual(parser.parse_args(['--timeframe', '5m']).timeframe, '5m')
        for minute in (0, 5):
            Candle.objects.create(pair=self.pair, timeframe='5m', timestamp=self.now.replace(minute=minute),
                                  open=100, high=101, low=99, close=100, volume=1)
        metrics = DataQualityChecker.check_pair(self.pair, '5m', now=self.now)['metrics']
        self.assertEqual((metrics['bars'], metrics['age_minutes']), (1, 2))

    def test_bybit_service_error_splits_window_without_changing_source(self):
        from ccxt import ExchangeError
        from .study_bars import reconcile
        public = self.public_client()

        def constrained(*args, **kwargs):
            if kwargs['limit'] > 150:
                raise ExchangeError('bybit {"retCode":10016,"retMsg":"svc error: Get kline failed"}')
            return self.bars(*args, **kwargs)

        public.exchange.fetch_ohlcv.side_effect = constrained
        self.assertEqual(reconcile(public, self.pair, '5m', self.now), (300, 300, 0))
        self.assertEqual(Candle.objects.count(), 0)

    @patch('django.utils.timezone.now', return_value=now)
    def test_sync_history_discards_forming_outcome_bars(self, clock):
        collector = CryptoCollector('bybit')
        for tf, minutes in [('5m', 5), ('15m', 15)]:
            forming = self.now.replace(minute=5 if minutes == 5 else 0)
            closed = forming - timedelta(minutes=minutes)
            rows = [[int(t.timestamp() * 1000), 100, 101, 99, 100, 2] for t in (closed, forming)]
            with patch.object(collector, 'fetch_ohlcv_range', return_value=rows), \
                 patch.object(collector, 'fetch_funding_history', return_value=[]):
                result = collector.sync_history(self.pair.symbol, tf, account=self.account, skip_oi=True)
            self.assertEqual(result['candles'], 1)
            self.assertEqual(Candle.objects.get(timeframe=tf).timestamp, closed)

    @patch('django.utils.timezone.now', return_value=now)
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_scheduler_records_both_plans_without_watchlist(self, factory, clock):
        eth = TradingPair.objects.create(exchange=self.account, symbol='ETH/USDT:USDT')
        TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT')
        other = ExchangeAccount.objects.create(name='Other')
        TradingPair.objects.create(exchange=other, symbol=self.pair.symbol)
        regular = factory.return_value
        self.settings.max_pairs_by_liquidity = 1
        self.settings.save()
        regular.fetch_market_snapshot.return_value = {'BTC/USDT': {'turnover_24h': 1000}}
        regular.fetch_and_save_derivatives.return_value = None
        regular.fetch_ohlcv_rows.return_value = []
        public = self.public_client()
        factory.side_effect = lambda *args: public if args == ('bybit',) else regular
        with patch('apps.strategies.snapshots.RadarSnapshotService.refresh_for_account'):
            run_market_data_scheduler()
            self.assertEqual(Candle.objects.count(), 2400)
            for tf in ('5m', '15m', '1h', '4h'):
                series = Candle.objects.filter(pair=self.pair, timeframe=tf).order_by('-timestamp')
                self.assertEqual(series.count(), 300)
                series[25].delete()
                if tf.endswith('h'):
                    series.filter(pk=series[0].pk).update(close=100)
            run_market_data_scheduler()
        self.assertEqual(Candle.objects.count(), 2400)
        self.assertEqual(Candle.objects.filter(close=107, pair=self.pair).count(), 2)
        self.assertEqual(Candle.objects.filter(pair=eth).count(), 1200)
        self.assertFalse(any(call.args[0] == self.pair.symbol and call.args[1] == self.account
                             for call in regular.fetch_and_save_derivatives.call_args_list))
        factory.assert_any_call('bybit')
        self.assertEqual(public.exchange.fetch_ohlcv.call_count, 16)
        self.assertEqual(public.exchange.close.call_count, 2)
        self.assertCountEqual(SignalIdea.objects.values_list('strategy', 'timeframe'),
                              [(s, t) for s in ('trend_breakout', 'triple_supertrend') for t in ('1h', '4h')])
        for idea in SignalIdea.objects.all():
            self.assertEqual((idea.account_id, idea.pair_id, idea.original_group, idea.comparable),
                             (1, self.pair.pk, 'observed', True))
            self.assertEqual(idea.signal['params']['max_hold_bars'], {'1h': 48, '4h': 24}[idea.timeframe])
            self.assertTrue(review_snapshot(idea, self.now)['available'])
            self.assertEqual(idea.expires_at, self.now.replace(minute=0, hour=13 if idea.timeframe == '1h' else 16))
        self.assertFalse(TradeProposal.objects.exists() or Order.objects.exists() or SignalReview.objects.exists())
        self.assertTrue(RadarSnapshot.objects.filter(account=self.account, pair=self.pair).exists())
        with CaptureQueriesContext(connection) as queries:
            collect_study(self.account, [self.pair], self.settings, factory)
        self.assertFalse([q for q in queries if 'market_data_candle' in q['sql'] and
                          q['sql'].startswith(('INSERT', 'UPDATE', 'DELETE'))])

        def partial(symbol, timeframe, **kwargs):
            rows = self.bars(symbol, timeframe, **kwargs)
            return rows[:20] + rows[21:] if timeframe == '1h' else rows

        public.exchange.fetch_ohlcv.side_effect = partial
        SignalIdea.objects.all().delete()
        collect_study(self.account, [self.pair], self.settings, factory)
        self.assertCountEqual(SignalIdea.objects.values_list('timeframe', flat=True), ['4h', '4h'])
        public.exchange.fetch_ohlcv.side_effect = lambda *a, **kw: self.bars(*a, **kw)[:-1]
        SignalIdea.objects.all().delete()
        collect_study(self.account, [self.pair], self.settings, factory)
        self.assertFalse(SignalIdea.objects.exists())
        self.assertFalse(RadarSnapshot.objects.get(pair=self.pair).scan_payload.get('links'))
        public.exchange.fetch_ohlcv.side_effect = OSError('offline')
        SignalIdea.objects.all().delete()
        collect_study(self.account, [self.pair], self.settings, factory)
        self.assertFalse(SignalIdea.objects.exists())
        self.assertFalse(RadarSnapshot.objects.get(pair=self.pair).scan_payload.get('links'))

    @patch('django.utils.timezone.now', return_value=now)
    @patch('apps.market_data.services.ccxt.bybit')
    def test_repair_dry_run_and_apply_cover_90_days_and_older_gaps(self, bybit, clock):
        eth = TradingPair.objects.create(exchange=self.account, symbol='ETH/USDT:USDT')
        TradingPair.objects.create(exchange=self.account, symbol='SOL/USDT:USDT')
        bybit.return_value.load_markets.return_value = {
            p.symbol: {'linear': True, 'swap': True, 'settle': 'USDT'} for p in (self.pair, eth)}
        bybit.return_value.fetch_ohlcv.side_effect = self.bars
        for tf in ('1h', '4h'):
            for days in (100, 98):
                stamp = self.now.replace(minute=0) - timedelta(days=days)
                Candle.objects.create(pair=self.pair, timeframe=tf, timestamp=stamp,
                                      open=100, high=101, low=99, close=100, volume=5)
        out = StringIO()
        call_command('repair_btc_eth', stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertEqual(Candle.objects.count(), 4)
        call_command('repair_btc_eth', '--apply', stdout=out)
        for pair in (self.pair, eth):
            for tf, expected in [('5m', 25920), ('15m', 8640)]:
                self.assertEqual(Candle.objects.filter(pair=pair, timeframe=tf).count(), expected)
        for tf, expected in [('1h', 2400), ('4h', 600)]:
            self.assertEqual(Candle.objects.filter(pair=self.pair, timeframe=tf).count(), expected)
        self.assertEqual(set(Candle.objects.values_list('pair_id', flat=True)), {self.pair.pk, eth.pk})
        self.assertFalse(Candle.objects.filter(close=100).exists())
        self.assertFalse(SignalIdea.objects.exists() or RadarSnapshot.objects.exists())
        self.assertNotIn('apiKey', bybit.call_args.args[0])
        bybit.return_value.fetch_ohlcv.side_effect = None
        bybit.return_value.fetch_ohlcv.return_value = []
        with self.assertRaises(CommandError):
            call_command('repair_btc_eth', '--apply', stdout=out)

    def test_wrong_mode_or_venue_and_missing_linear_swap_fail_closed(self):
        factory = Mock()
        self.settings.execution_mode = 'EXPERT'
        collect_study(self.account, [self.pair], self.settings, factory)
        self.settings.execution_mode = 'SIGNALS'
        self.account.exchange_id = 'binance'
        collect_study(self.account, [self.pair], self.settings, factory)
        factory.assert_not_called()
        self.account.exchange_id = 'bybit'
        factory.return_value.get_market.return_value = {'swap': False, 'linear': False}
        collect_study(self.account, [self.pair], self.settings, factory)
        factory.return_value.exchange.fetch_ohlcv.assert_not_called()
        self.assertFalse(RadarSnapshot.objects.exists())
