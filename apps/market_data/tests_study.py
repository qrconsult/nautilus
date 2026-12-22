from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Order, SignalIdea, SignalReview, TradeProposal
from apps.execution.signal_review import review_snapshot
from apps.market_data.management.commands import check_data, sync_history
from apps.market_data.models import Candle
from apps.market_data.quality import DataQualityChecker
from apps.market_data.services import CryptoCollector
from apps.market_data.study import collect_study
from apps.market_data.tasks import run_market_data_scheduler
from apps.strategies.models import RadarSnapshot


class StudyTests(TestCase):
    now = datetime(2026, 12, 22, 12, 7, tzinfo=timezone.utc)

    def setUp(self):
        self.account = ExchangeAccount.objects.create(pk=1, name='Study', exchange_id='bybit')
        self.pair = TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT:USDT')
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.execution_mode = 'SIGNALS'
        self.settings.strategy_mode = 'WATCHLIST'
        self.settings.save()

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
        regular.fetch_market_snapshot.return_value = {}
        regular.fetch_and_save_derivatives.return_value = None
        regular.fetch_ohlcv_rows.return_value = []
        public = CryptoCollector('bybit')
        factory.side_effect = lambda *args: public if args == ('bybit',) else regular
        public._markets_cache = {p.symbol: {'linear': True, 'swap': True, 'settle': 'USDT'}
                                 for p in (self.pair, eth)}

        def bars(symbol, timeframe, **kwargs):
            self.assertIn(symbol, (self.pair.symbol, eth.symbol))
            minutes = {'5m': [0, 0, 5], '15m': [-15, 0]}[timeframe]
            return [[int((self.now.replace(minute=0) + timedelta(minutes=m)).timestamp()*1000),
                     100, 102, 98, 100, 5] for m in minutes]

        public.exchange.fetch_ohlcv = Mock(side_effect=bars)
        public.exchange.close = Mock()
        for tf, hour in [('1h', 11), ('4h', 8)]:
            # Flat bearish bars, then a break through all three bands and the channel.
            last = self.now.replace(hour=hour, minute=0)
            Candle.objects.bulk_create([
                Candle(pair=self.pair, timeframe=tf, timestamp=last - timedelta(hours=i*(12-hour)),
                       open=100, high=101 if i else 108, low=99, close=99.5 if i else 107, volume=5)
                for i in range(260)
            ])

        with patch('apps.strategies.snapshots.RadarSnapshotService.refresh_for_account'):
            run_market_data_scheduler()
            run_market_data_scheduler()
        self.assertCountEqual(Candle.objects.filter(timeframe__in=['5m', '15m']).values_list('pair_id', 'timeframe'),
                              [(p.pk, tf) for p in (self.pair, eth) for tf in ('5m', '15m')])
        factory.assert_any_call('bybit')
        self.assertEqual(public.exchange.fetch_ohlcv.call_count, 4)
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
        clock.return_value = self.now + timedelta(hours=4)
        SignalIdea.objects.all().delete()
        collect_study(self.account, [self.pair], self.settings, factory)
        self.assertFalse(SignalIdea.objects.exists())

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
