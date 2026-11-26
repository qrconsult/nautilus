from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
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

    @patch('apps.market_data.tasks.TelegramNotifier.send_signal_alert')
    @patch('apps.market_data.tasks.Orchestrator.evaluate')
    @patch('apps.market_data.tasks.LLMSanityChecker.evaluate_signal')
    @patch('apps.market_data.tasks.ExecutionEngine.calculate_position_size')
    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing')
    @patch('apps.market_data.tasks.ModerateTrendStrategy')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_hybrid_creates_proposal_without_order(
        self, collector_cls, strategy_cls, trailing, sizing, llm, orchestrate, alert,
    ):
        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('100'),
        )
        collector.fetch_and_save_candles.return_value = None
        strategy_cls.return_value.analyze.return_value = {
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
    @patch('apps.market_data.tasks.ModerateTrendStrategy')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_expert_does_not_auto_execute(
        self, collector_cls, strategy_cls, trailing, sizing, llm, orchestrate, alert,
    ):
        self.settings.execution_mode = 'EXPERT'
        self.settings.save()
        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('100'),
        )
        collector.fetch_and_save_candles.return_value = None
        strategy_cls.return_value.analyze.return_value = {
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
