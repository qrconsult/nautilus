from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.test.utils import tag
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory
from apps.market_data.quality import DataQualityChecker
from apps.market_data.services import CryptoCollector
from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.execution.models import Position, TradeProposal
from apps.core.models import SystemHeartbeat
from apps.market_data.tasks import run_market_data_scheduler
from apps.strategies.carry_execution import CarryEngine


class FundingTimeParsingTests(SimpleTestCase):
    """
    Разные биржи отдают расписание funding по-разному.
    Парсер обязан вернуть будущий момент расчёта, иначе выплаты не начисляются.
    """

    def _future_ms(self, hours=2):
        dt = datetime.now(tz=dt_timezone.utc) + timedelta(hours=hours)
        return int(dt.timestamp() * 1000)

    def test_unified_next_funding_timestamp_wins(self):
        expected = self._future_ms(8)
        parsed = CryptoCollector._parse_funding_time(
            {'nextFundingTimestamp': expected, 'fundingTimestamp': self._future_ms(4)}
        )
        self.assertEqual(int(parsed.timestamp() * 1000), expected)

    def test_bybit_style_raw_next_funding_time(self):
        expected = self._future_ms(6)
        parsed = CryptoCollector._parse_funding_time({
            'nextFundingTimestamp': None,
            'info': {'nextFundingTime': str(expected), 'fundingIntervalHour': '8'},
        })
        self.assertEqual(int(parsed.timestamp() * 1000), expected)

    def test_past_funding_timestamp_rolls_forward_by_interval(self):
        now = datetime.now(tz=dt_timezone.utc)
        previous = int((now - timedelta(hours=2)).timestamp() * 1000)
        parsed = CryptoCollector._parse_funding_time({
            'fundingTimestamp': previous,
            'interval': '8h',
        })
        self.assertGreater(parsed, now)
        # 8-часовой интервал: следующий расчёт не дальше 8 часов
        self.assertLessEqual(parsed - now, timedelta(hours=8))

    def test_returns_none_without_schedule(self):
        self.assertIsNone(CryptoCollector._parse_funding_time({}))
        self.assertIsNone(CryptoCollector._parse_funding_time({'info': {}}))


class DataQualityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='dq-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='DQ', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def _seed(self, bars=300, last_hours_ago=1, gap_at=None, bad_ohlc=False):
        for i in range(bars):
            ts = self.now - timedelta(hours=last_hours_ago + (bars - 1 - i))
            if gap_at is not None and gap_at <= i < gap_at + 8:
                continue
            price = 100 + i * 0.01
            high = price + 2
            low = price - 2
            if bad_ohlc and i == bars - 2:
                high = price - 5
            Candle.objects.create(
                pair=self.pair, timeframe='1h', timestamp=ts,
                open=Decimal(str(price)), high=Decimal(str(high)),
                low=Decimal(str(low)), close=Decimal(str(price + 0.5)),
                volume=Decimal('10'),
            )
        for i in range(0, 7 * 24, 8):
            FundingHistory.objects.create(
                pair=self.pair,
                timestamp=self.now - timedelta(hours=1 + i),
                rate=Decimal('0.0001'), interval_hours=8, source='bybit',
            )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=self.now, funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1'), open_interest_usd=Decimal('1000'),
            mark_price=Decimal('103'),
        )

    def test_good_data_passes_and_ignores_forming_candle(self):
        self._seed()
        Candle.objects.create(
            pair=self.pair, timeframe='1h', timestamp=self.now,
            open=Decimal('100'), high=Decimal('110'), low=Decimal('90'),
            close=Decimal('105'), volume=Decimal('1'),
        )
        result = DataQualityChecker.check_pair(self.pair, '1h', now=self.now)
        self.assertTrue(result['ok'], result['issues'])
        self.assertEqual(
            result['metrics']['last_closed'],
            (self.now - timedelta(hours=1)).isoformat(),
        )

    def test_stale_data_blocks(self):
        self._seed(last_hours_ago=10)
        result = DataQualityChecker.check_pair(self.pair, '1h', now=self.now)
        self.assertFalse(result['ok'])
        self.assertIn('STALE_CANDLES', [i['code'] for i in result['issues']])

    def test_large_gap_blocks(self):
        self._seed(gap_at=150)
        result = DataQualityChecker.check_pair(self.pair, '1h', now=self.now)
        self.assertFalse(result['ok'])
        self.assertIn('GAPS', [i['code'] for i in result['issues']])

    def test_bad_ohlc_blocks(self):
        self._seed(bad_ohlc=True)
        result = DataQualityChecker.check_pair(self.pair, '1h', now=self.now)
        self.assertFalse(result['ok'])
        self.assertIn('BAD_OHLC', [i['code'] for i in result['issues']])

    def _seed_timeframe(self, timeframe, bars, step, range_pct, mark_multiplier=1.0):
        """Свечи нужного таймфрейма с заданным размахом и mark price."""
        for i in range(bars):
            ts = self.now - step * (bars - i)
            price = 100 + i * 0.1
            high = price * (1 + range_pct / 100.0)
            low = price * (1 - range_pct / 100.0)
            Candle.objects.create(
                pair=self.pair, timeframe=timeframe, timestamp=ts,
                open=Decimal(str(price)), high=Decimal(str(high)),
                low=Decimal(str(low)), close=Decimal(str(price)),
                volume=Decimal('10'),
            )
        last_close = 100 + (bars - 1) * 0.1
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=self.now, funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1'), open_interest_usd=Decimal('1000'),
            mark_price=Decimal(str(last_close * mark_multiplier)),
        )

    def test_daily_deviation_within_volatility_passes(self):
        # На 1d между закрытием свечи и сейчас проходит почти сутки. Размах
        # свечи 4%, а расхождение 3% — это обычный ход цены, а не поломка.
        self._seed_timeframe('1d', bars=40, step=timedelta(days=1), range_pct=2.0,
                             mark_multiplier=1.03)
        result = DataQualityChecker.check_pair(self.pair, '1d', now=self.now)
        codes = [i['code'] for i in result['issues'] if i['severity'] == 'ERROR']
        self.assertNotIn('MARK_DEVIATION', codes, result['issues'])
        self.assertTrue(result['ok'], result['issues'])
        self.assertGreater(result['metrics']['mark_deviation_limit_pct'], 3.0)

    def test_hourly_deviation_still_blocks(self):
        # На 1h размах свечи около 0.5%: расхождение 5% — это уже битые данные.
        self._seed_timeframe('1h', bars=40, step=timedelta(hours=1), range_pct=0.25,
                             mark_multiplier=1.05)
        result = DataQualityChecker.check_pair(self.pair, '1h', now=self.now)
        self.assertFalse(result['ok'])
        self.assertIn('MARK_DEVIATION', [i['code'] for i in result['issues']])
        self.assertEqual(result['metrics']['mark_deviation_limit_pct'], 2.0)

    def test_deviation_limit_follows_volatility(self):
        self._seed_timeframe('1d', bars=40, step=timedelta(days=1), range_pct=3.0)
        result = DataQualityChecker.check_pair(self.pair, '1d', now=self.now)
        atr = result['metrics']['atr_pct']
        limit = result['metrics']['mark_deviation_limit_pct']
        self.assertIsNotNone(atr)
        self.assertAlmostEqual(limit, min(15.0, max(2.0, 1.5 * atr)), places=2)


class SchedulerExecutionModeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='sched-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Sched Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        self.profile.has_completed_onboarding = True
        self.profile.is_autopilot_enabled = True
        self.profile.trading_mode = 'PAPER'
        self.profile.save()
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.strategy_mode = 'MODERATE_TREND'
        self.settings.execution_mode = 'HYBRID'
        self.settings.allow_live_trading = False
        self.settings.save()

    def _decision(self):
        return {
            'paths': [
                {'path': 'DIRECTIONAL', 'status': 'READY', 'allocation_pct': 35.0,
                 'reason': 'test'},
            ],
            'allocated_pct': 35.0,
            'cash_pct': 65.0,
            'regime': 'CHOP',
            'reasons': [],
        }

    @patch('apps.market_data.tasks.ResearchGate.evaluate')
    @patch('apps.market_data.tasks.TelegramNotifier.send_signal_alert')
    @patch('apps.market_data.tasks.Orchestrator.evaluate')
    @patch('apps.market_data.tasks.LLMSanityChecker.evaluate_signal')
    @patch('apps.market_data.tasks.ExecutionEngine.calculate_position_size')
    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing')
    @patch('apps.market_data.tasks.evaluate_active_strategy')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_hybrid_creates_proposal_without_order(
        self, collector_cls, eval_strategy, trailing, sizing, llm, orchestrate, alert, gate,
    ):
        gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('100'),
        )
        collector.fetch_and_save_candles.return_value = None
        eval_strategy.return_value = {
            'action': 'LONG', 'entry_price': 100, 'stop_loss': 95,
            'take_profit': 110, 'reason': 'test signal', 'strategy': 'moderate_trend',
        }
        llm.return_value = SimpleNamespace(is_approved=True, available=True)
        sizing.return_value = Decimal('100')
        trailing.return_value = []
        orchestrate.return_value = self._decision()

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.count(), 1)
        proposal = TradeProposal.objects.get()
        self.assertEqual(proposal.status, 'PENDING')
        self.assertEqual(proposal.side, 'LONG')
        self.assertFalse(Position.objects.filter(status='OPEN').exists())

    @patch('apps.market_data.tasks.TelegramNotifier.send_signal_alert')
    @patch('apps.market_data.tasks.Orchestrator.evaluate')
    @patch('apps.market_data.tasks.LLMSanityChecker.evaluate_signal')
    @patch('apps.market_data.tasks.ExecutionEngine.calculate_position_size')
    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing')
    @patch('apps.market_data.tasks.evaluate_active_strategy')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_expert_does_not_auto_execute(
        self, collector_cls, eval_strategy, trailing, sizing, llm, orchestrate, alert,
    ):
        self.settings.execution_mode = 'EXPERT'
        self.settings.save()
        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('100'),
        )
        collector.fetch_and_save_candles.return_value = None
        eval_strategy.return_value = {
            'action': 'LONG', 'entry_price': 100, 'stop_loss': 95,
            'take_profit': 110, 'reason': 'test signal', 'strategy': 'moderate_trend',
        }
        llm.return_value = SimpleNamespace(is_approved=True, available=True)
        sizing.return_value = Decimal('100')
        trailing.return_value = []

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.count(), 0)
        self.assertFalse(Position.objects.filter(status='OPEN').exists())


class SchedulerCarryIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='sched-carry', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Sched Carry', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            min_notional=Decimal('5'),
        )
        self.profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        self.profile.has_completed_onboarding = True
        self.profile.is_autopilot_enabled = True
        self.profile.trading_mode = 'PAPER'
        self.profile.save()
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.strategy_mode = 'CARRY_ONLY'
        self.settings.carry_execution_enabled = True
        self.settings.save()

    def _collector(self):
        return SimpleNamespace(
            fetch_market_snapshot=lambda *args, **kwargs: {},
            fetch_ohlcv_rows=lambda *args, **kwargs: [],
            save_candles=lambda *args, **kwargs: 0,
            fetch_and_save_derivatives=lambda *args, **kwargs: SimpleNamespace(
                mark_price=Decimal('100'), spot_price=Decimal('100'),
                funding_rate=Decimal('0.0002'),
            ),
            fetch_and_save_candles=lambda *args, **kwargs: None,
        )

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing')
    @patch('apps.market_data.tasks.CarryEngine.manage_account')
    @patch('apps.market_data.tasks.Orchestrator.evaluate')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_hybrid_marks_carry_but_never_opens(
        self, collector_cls, orchestrate, manage, trailing,
    ):
        self.settings.execution_mode = 'HYBRID'
        self.settings.save()
        collector_cls.return_value = self._collector()
        orchestrate.return_value = {'paths': [], 'allocated_pct': 0, 'cash_pct': 100}
        manage.return_value = {
            'opened': 0, 'updated': 0, 'errors': [], 'updates': [], 'candidates': [],
        }
        trailing.return_value = []

        run_market_data_scheduler()

        manage.assert_called_once()
        self.assertFalse(manage.call_args.kwargs['allow_open'])
        self.assertEqual(manage.call_args.kwargs['capital_pct'], Decimal('0'))
        prices = manage.call_args.kwargs['prices']
        self.assertEqual(prices['BTC/USDT:USDT'][0], Decimal('100'))
        self.assertEqual(prices['BTC/USDT:USDT'][1], Decimal('100'))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing')
    @patch('apps.market_data.tasks.CarryEngine.manage_account')
    @patch('apps.market_data.tasks.CarryEngine.analyze_pair')
    @patch('apps.market_data.tasks.Orchestrator.evaluate')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_yolo_carry_only_opens_with_orchestrator_allocation(
        self, collector_cls, orchestrate, analyze, manage, trailing,
    ):
        self.settings.execution_mode = 'YOLO'
        self.settings.save()
        collector_cls.return_value = self._collector()
        analyze.return_value = {'is_actionable': True, 'net_apr_pct': 8.5}
        orchestrate.return_value = {
            'paths': [
                {'path': 'CARRY', 'status': 'READY', 'allocation_pct': 35.0},
                {'path': 'DIRECTIONAL', 'status': 'DISABLED', 'allocation_pct': 0.0},
            ],
            'allocated_pct': 35.0, 'cash_pct': 65.0,
        }
        manage.return_value = {
            'opened': 1, 'updated': 0, 'errors': [], 'updates': [], 'candidates': [],
        }
        trailing.return_value = []

        run_market_data_scheduler()

        manage.assert_called_once()
        self.assertTrue(manage.call_args.kwargs['allow_open'])
        self.assertEqual(manage.call_args.kwargs['capital_pct'], Decimal('35'))
        heartbeat = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(heartbeat.details['carry_opened'], 1)


class CollectorPublicFallbackAndBackfillTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='col-fb', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit FB', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )

    @tag('network')
    def test_unlisted_symbol_uses_public_exchange_fallback_and_auto_backfills_funding(self):
        now_ms = int(timezone.now().timestamp() * 1000)
        bybit_ex = MagicMock()
        bybit_ex.load_markets.return_value = {'BTC/USDT:USDT': {'symbol': 'BTC/USDT:USDT', 'active': True}}

        binance_ex = MagicMock()
        binance_ex.markets = {'TON/USDT:USDT': {'symbol': 'TON/USDT:USDT', 'active': True}}
        binance_ex.load_markets.return_value = binance_ex.markets
        binance_ex.fetch_ohlcv.return_value = [
            [now_ms - 14400 * 1000, 5.1, 5.2, 5.0, 5.15, 10000.0],
        ]
        binance_ex.fetch_funding_rate.return_value = {'fundingRate': 0.0001, 'markPrice': 5.16}
        binance_ex.fetch_open_interest.return_value = {'openInterestAmount': 1000, 'openInterestValue': 5160}
        binance_ex.fetch_funding_rate_history.return_value = [
            {'timestamp': now_ms - 3600 * 1000, 'fundingRate': 0.0001},
        ]

        with patch('apps.market_data.services.ccxt.bybit', return_value=bybit_ex), \
             patch('apps.market_data.services.ccxt.binance', return_value=binance_ex):
            col = CryptoCollector('bybit', self.account)
            saved = col.fetch_and_save_candles('TON/USDT:USDT', '4h', limit=10, account=self.account)
            metric = col.fetch_and_save_derivatives('TON/USDT:USDT', account=self.account)

        self.assertEqual(saved, 1)
        self.assertIsNotNone(metric)
        self.assertEqual(metric.mark_price, Decimal('5.16'))
        pair = TradingPair.objects.get(exchange=self.account, symbol='TON/USDT:USDT')
        self.assertEqual(Candle.objects.filter(pair=pair, timeframe='4h').count(), 1)
        self.assertEqual(FundingHistory.objects.filter(pair=pair).count(), 1)


class EvaluationCachePerformanceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='cache-perf', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit Perf', exchange_id='bybit',
            balance_usdt=Decimal('2000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        start = now - timedelta(hours=4 * 245)
        rows = [
            Candle(
                pair=self.pair, timeframe='4h', timestamp=start + timedelta(hours=4 * i),
                open=Decimal('50000'), high=Decimal('50200'), low=Decimal('49800'),
                close=Decimal('50100'), volume=Decimal('100'),
            )
            for i in range(245)
        ]
        Candle.objects.bulk_create(rows)
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(),
            mark_price=Decimal('50100'), funding_rate=Decimal('0.0001'),
            open_interest=Decimal('100000'),
        )

    def test_evaluation_cache_reuses_candles_and_quality_within_request(self):
        from apps.market_data.quality import (
            DataQualityChecker,
            closed_candle_cutoff,
            evaluation_cache,
            fetch_closed_candles_tuples,
        )

        with evaluation_cache():
            q1 = DataQualityChecker.check_pair(self.pair, '4h', lookback=260)
            self.assertTrue(q1['ok'])
            with self.assertNumQueries(0):
                q2 = DataQualityChecker.check_pair(self.pair, '4h', lookback=260)
                bars_260 = fetch_closed_candles_tuples(self.pair, '4h', lookback=260, cutoff=closed_candle_cutoff('4h'))
                bars_60 = fetch_closed_candles_tuples(self.pair, '4h', lookback=60, cutoff=closed_candle_cutoff('4h'))
            self.assertEqual(q2, q1)
            self.assertEqual(len(bars_60), 60)
            self.assertGreaterEqual(len(bars_260), 200)


class MarketSnapshotTests(TestCase):
    """Один запрос отдаёт цену, оборот, фандинг и OI по всему рынку."""

    def _collector(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {
                'BTC/USDT:USDT': {'id': 'BTCUSDT', 'linear': True, 'swap': True},
                'ETH/USDT:USDT': {'id': 'ETHUSDT', 'linear': True, 'swap': True},
                'BTC/USDC:USDC': {'id': 'BTCUSDC', 'linear': True, 'swap': True},
            }
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')
        return collector, client

    def test_snapshot_maps_raw_symbols_to_unified(self):
        collector, client = self._collector()
        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000',
             'fundingRate': '0.0001', 'openInterest': '1200', 'openInterestValue': '60000000'},
            {'symbol': 'ETHUSDT', 'lastPrice': '3000', 'turnover24h': '500000000',
             'fundingRate': '0.0002', 'openInterest': '900', 'openInterestValue': '2700000'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertEqual(set(snap), {'BTC/USDT:USDT', 'ETH/USDT:USDT'})
        btc = snap['BTC/USDT:USDT']
        self.assertEqual(btc['price'], Decimal('50000'))
        self.assertEqual(btc['turnover_24h'], Decimal('1000000000'))
        self.assertEqual(btc['funding_rate'], Decimal('0.0001'))
        self.assertEqual(btc['open_interest_usd'], Decimal('60000000'))

    def test_snapshot_returns_empty_dict_on_error(self):
        collector, client = self._collector()
        client.publicGetV5MarketTickers.side_effect = RuntimeError('сеть недоступна')

        self.assertEqual(collector.fetch_market_snapshot(), {})

    def test_snapshot_carries_next_funding_time(self):
        """Без next_funding_time funding перестаёт начисляться по открытым позициям."""
        collector, client = self._collector()
        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000',
             'fundingRate': '0.0001', 'nextFundingTime': '1700000000000'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertIsNotNone(snap['BTC/USDT:USDT']['next_funding_time'])
        self.assertEqual(
            int(snap['BTC/USDT:USDT']['next_funding_time'].timestamp() * 1000),
            1700000000000,
        )

    def test_snapshot_marks_funding_unknown_when_fields_absent(self):
        """USDC dated futures Bybit не отдают funding: признак должен быть False."""
        collector, client = self._collector()
        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000',
             'fundingRate': '0.0001', 'nextFundingTime': '1700000000000'},
            {'symbol': 'BTCUSDC', 'lastPrice': '50000', 'turnover24h': '1000000'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertTrue(snap['BTC/USDT:USDT']['funding_known'])
        self.assertFalse(snap['BTC/USDC:USDC']['funding_known'])

    def test_snapshot_ignores_spot_market_with_same_raw_id(self):
        """Спотовый BTCUSDT не должен подменять контракт BTCUSDT."""
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {
                'BTC/USDT': {'id': 'BTCUSDT', 'spot': True},
                'BTC/USDT:USDT': {'id': 'BTCUSDT', 'contract': True, 'swap': True},
            }
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertIn('BTC/USDT:USDT', snap)
        self.assertNotIn('BTC/USDT', snap)

    def test_snapshot_treats_zero_funding_time_as_missing(self):
        """nextFundingTime = 0 — это «не задано», а не 1 января 1970 года."""
        collector, client = self._collector()
        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000',
             'nextFundingTime': '0'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertIsNone(snap['BTC/USDT:USDT']['next_funding_time'])


class DerivativesFromSnapshotTests(TestCase):
    """Со снимком рынка метрика пишется без единого запроса по паре."""

    def setUp(self):
        self.user = User.objects.create_user(username='snap-user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Snap', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )

    def test_snapshot_row_skips_per_pair_requests(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        row = {
            'price': Decimal('50000'),
            'turnover_24h': Decimal('1000000000'),
            'funding_rate': Decimal('0.0001'),
            'open_interest': Decimal('1200'),
            'open_interest_usd': Decimal('60000000'),
            'next_funding_time': None,
            'funding_known': True,
        }
        metric = collector.fetch_and_save_derivatives(
            'BTC/USDT:USDT', self.account, snapshot_row=row,
        )

        client.fetch_funding_rate.assert_not_called()
        # Спот-цена для BTC/ETH запрашивается отдельным spot-клиентом и остаётся
        # прежним поведением; проверяем, что по самой паре тикер не запрашивался.
        self.assertNotIn(call('BTC/USDT:USDT'), client.fetch_ticker.call_args_list)
        client.fetch_open_interest.assert_not_called()
        # Читаем обратно из базы: так проверяется и запись, и точность полей.
        saved = DerivativesMetric.objects.get(pk=metric.pk)
        self.assertEqual(saved.mark_price, Decimal('50000'))
        self.assertEqual(saved.funding_rate, Decimal('0.0001'))
        self.assertEqual(saved.open_interest_usd, Decimal('60000000'))

    def test_snapshot_row_keeps_next_funding_time(self):
        """Funding начисляется по next_funding_time; без него выплаты не идут."""
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        funding_at = datetime(2026, 1, 1, 8, 0, tzinfo=dt_timezone.utc)
        row = {
            'price': Decimal('50000'),
            'turnover_24h': Decimal('1000000000'),
            'funding_rate': Decimal('0.0001'),
            'open_interest': Decimal('1200'),
            'open_interest_usd': Decimal('60000000'),
            'next_funding_time': funding_at,
            'funding_known': True,
        }
        metric = collector.fetch_and_save_derivatives(
            'BTC/USDT:USDT', self.account, snapshot_row=row,
        )

        self.assertEqual(metric.next_funding_time, funding_at)

    def test_without_snapshot_row_keeps_network_path(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            client.fetch_funding_rate.return_value = {
                'fundingRate': 0.0003, 'markPrice': 49000,
            }
            client.fetch_open_interest.return_value = {
                'openInterestAmount': 100, 'openInterestValue': 4900000,
            }
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        metric = collector.fetch_and_save_derivatives('BTC/USDT:USDT', self.account)

        client.fetch_funding_rate.assert_called_once()
        self.assertEqual(metric.mark_price, Decimal('49000'))

    def test_snapshot_without_funding_goes_to_network(self):
        """Общий тикер не отдаёт funding: пара идёт сетевым путём, а не нулём."""
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            client.fetch_funding_rate.return_value = {
                'fundingRate': 0.0002,
                'markPrice': 50000,
                'nextFundingTimestamp': 1700000000000,
            }
            client.fetch_open_interest.return_value = {
                'openInterestAmount': 100, 'openInterestValue': 5000000,
            }
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        row = {
            'price': Decimal('50000'),
            'turnover_24h': Decimal('1000000000'),
            'funding_rate': None,
            'open_interest': None,
            'open_interest_usd': None,
            'next_funding_time': None,
            'funding_known': False,
        }
        metric = collector.fetch_and_save_derivatives(
            'BTC/USDT:USDT', self.account, snapshot_row=row,
        )

        client.fetch_funding_rate.assert_called_once()
        self.assertEqual(metric.funding_rate, Decimal('0.0002'))
        self.assertIsNotNone(metric.next_funding_time)


class CandleFetchSplitTests(TestCase):
    """Сеть и запись разделены: поток не трогает базу."""

    def setUp(self):
        self.user = User.objects.create_user(username='candle-user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Candles', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

    def test_fetch_ohlcv_rows_does_not_touch_database(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            client.fetch_ohlcv.return_value = [
                [1700000000000, 1, 2, 0.5, 1.5, 100],
            ]
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        # Ноль запросов к базе — это и есть контракт: поток только ждёт биржу.
        with self.assertNumQueries(0):
            rows = collector.fetch_ohlcv_rows('BTC/USDT:USDT', '1h', 300)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['close'], Decimal('1.5'))
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 0)

    def test_save_candles_writes_and_is_idempotent(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            ccxt_mock.bybit.return_value = MagicMock()
            collector = CryptoCollector('bybit')

        rows = [{
            'timestamp': datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
            'open': Decimal('1'), 'high': Decimal('2'),
            'low': Decimal('0.5'), 'close': Decimal('1.5'), 'volume': Decimal('100'),
        }]

        self.assertEqual(collector.save_candles(self.pair, '1h', rows), 1)
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 1)
        self.assertEqual(collector.save_candles(self.pair, '1h', rows), 0)
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 1)
