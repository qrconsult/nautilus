from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.views import FRESHNESS_MAX_AGE, _freshness_warning
from apps.market_data.models import Candle
from apps.strategies.models import ArbScan, BacktestResult
from apps.strategies.snapshots import RadarSnapshotService


class FreshnessUiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='freshness_ui', password='pw')
        UserTradingProfile.objects.create(
            user=self.user, has_completed_onboarding=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Freshness Bybit',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            min_notional=Decimal('5'),
            is_active=True,
        )
        self.client.force_login(self.user)

    def test_freshness_constants_and_warning_semantics_unchanged(self):
        self.assertEqual(FRESHNESS_MAX_AGE, timedelta(days=1))
        self.assertEqual(RadarSnapshotService.STALE_AFTER_MINUTES, 15)
        self.assertEqual(_freshness_warning(None), '')
        self.assertEqual(_freshness_warning(''), '')
        self.assertEqual(_freshness_warning(timezone.now().isoformat()), '')
        self.assertEqual(
            _freshness_warning((timezone.now() - timedelta(days=2)).isoformat()),
            'Данные старше 1 суток — обновите источник перед принятием решения.',
        )

    def _arbitrage_scan(self, age):
        scan = ArbScan.objects.create(
            quotes_count=1,
            payload_json={'scanned_at': 'test', 'symbols': []},
        )
        ArbScan.objects.filter(pk=scan.pk).update(created_at=timezone.now() - age)
        return scan

    def test_arbitrage_freshness_fresh_stale_and_unknown(self):
        self._arbitrage_scan(timedelta(hours=1))
        fresh = self.client.get('/arbitrage/?account_id=1')
        self.assertEqual(fresh.status_code, 200)
        html = fresh.content.decode('utf-8')
        self.assertIn('data-freshness-state="fresh"', html)
        self.assertIn('>FRESH<', html)
        self.assertIn('data-as-of-age', html)
        self.assertIn('data-as-of-display', html)
        self.assertNotIn('data-freshness-state="stale"', html)

        ArbScan.objects.all().update(created_at=timezone.now() - timedelta(days=2))
        stale = self.client.get('/arbitrage/?account_id=1')
        html = stale.content.decode('utf-8')
        self.assertIn('data-freshness-state="stale"', html)
        self.assertIn('>STALE<', html)
        self.assertIn('Данные старше 1 суток', html)

        ArbScan.objects.all().delete()
        unknown = self.client.get('/arbitrage/?account_id=1')
        html = unknown.content.decode('utf-8')
        self.assertIn('data-freshness-state="unknown"', html)
        self.assertIn('>UNKNOWN<', html)
        self.assertIn('дата среза недоступна', html)
        self.assertNotIn('>FRESH<', html)
        self.assertNotIn('>STALE<', html)

    def _research_result(self, age):
        result = BacktestResult.objects.create(
            pair=self.pair,
            strategy='trend_breakout',
            timeframe='1h',
            engine_version='wf-v1',
            status='PASSED',
        )
        BacktestResult.objects.filter(pk=result.pk).update(
            created_at=timezone.now() - age,
        )
        return result

    def test_research_freshness_fresh_stale_and_unknown(self):
        self._research_result(timedelta(hours=1))
        with patch(
            'apps.strategies.cross_sectional.CrossSectionalMomentumEngine.get_live_ranking',
            return_value={'available': False},
        ):
            fresh = self.client.get('/research/?account_id=1')
        html = fresh.content.decode('utf-8')
        self.assertIn('id="researchFreshness"', html)
        self.assertIn('data-freshness-state="fresh"', html)
        self.assertIn('>FRESH<', html)
        self.assertIn('data-as-of-age', html)

        BacktestResult.objects.all().update(
            created_at=timezone.now() - timedelta(days=2),
        )
        with patch(
            'apps.strategies.cross_sectional.CrossSectionalMomentumEngine.get_live_ranking',
            return_value={'available': False},
        ):
            stale = self.client.get('/research/?account_id=1')
        html = stale.content.decode('utf-8')
        self.assertIn('data-freshness-state="stale"', html)
        self.assertIn('>STALE<', html)
        self.assertIn('Данные старше 1 суток', html)

        BacktestResult.objects.all().delete()
        with patch(
            'apps.strategies.cross_sectional.CrossSectionalMomentumEngine.get_live_ranking',
            return_value={'available': False},
        ):
            unknown = self.client.get('/research/?account_id=1')
        html = unknown.content.decode('utf-8')
        self.assertIn('data-freshness-state="unknown"', html)
        self.assertIn('дата среза недоступна', html)
        self.assertNotIn('>FRESH<', html)
        self.assertNotIn('>STALE<', html)

    def _research_cs_ranking(self, as_of, available=True):
        ranking = {
            'available': available,
            'as_of': as_of,
            'timeframe': '1d',
            'lookback_bars': 14,
            'top_k': 3,
            'universe_size': 10,
            'longs': [],
            'shorts': [],
        }
        return patch(
            'apps.strategies.cross_sectional.CrossSectionalMomentumEngine.get_live_ranking',
            return_value=ranking,
        )

    def test_research_cs_ranking_fresh_stale_and_unknown(self):
        with self._research_cs_ranking(timezone.now()):
            fresh = self.client.get('/research/?account_id=1')
        html = fresh.content.decode('utf-8')
        self.assertIn('data-cs-freshness-state="fresh"', html)
        self.assertIn('data-cs-freshness-badge', html)
        self.assertNotIn('Кросс-секционный рейтинг старше 1 суток', html)

        with self._research_cs_ranking(timezone.now() - timedelta(days=2)):
            stale = self.client.get('/research/?account_id=1')
        html = stale.content.decode('utf-8')
        self.assertIn('data-cs-freshness-state="stale"', html)
        self.assertIn('Кросс-секционный рейтинг старше 1 суток', html)
        self.assertTrue(stale.context['cs_ranking']['stale'])

        with self._research_cs_ranking(None, available=False):
            unknown = self.client.get('/research/?account_id=1')
        html = unknown.content.decode('utf-8')
        self.assertIn('data-cs-freshness-state="unknown"', html)
        self.assertIn('UNKNOWN · нет данных', html)
        self.assertNotIn('>FRESH<', html)

    def _strategy_candle(self, age):
        Candle.objects.create(
            pair=self.pair,
            timeframe='4h',
            timestamp=timezone.now() - age,
            open=Decimal('100'),
            high=Decimal('101'),
            low=Decimal('99'),
            close=Decimal('100.5'),
            volume=Decimal('1000'),
        )

    def test_strategies_freshness_fresh_stale_and_unknown(self):
        self._strategy_candle(timedelta(hours=8))
        fresh = self.client.get('/strategies/?account_id=1')
        self.assertEqual(fresh.status_code, 200)
        html = fresh.content.decode('utf-8')
        self.assertIn('id="strategiesFreshness"', html)
        self.assertIn('data-freshness-state="fresh"', html)
        self.assertIn('>FRESH<', html)
        self.assertIn('data-as-of-age', html)
        self.assertIn('Быстрая проверка на 500 свечах', html)

        Candle.objects.all().update(timestamp=timezone.now() - timedelta(days=3))
        stale = self.client.get('/strategies/?account_id=1')
        html = stale.content.decode('utf-8')
        self.assertIn('data-freshness-state="stale"', html)
        self.assertIn('>STALE<', html)
        self.assertIn('Данные старше 1 суток', html)

        Candle.objects.all().delete()
        unknown = self.client.get('/strategies/?account_id=1')
        html = unknown.content.decode('utf-8')
        self.assertIn('data-freshness-state="unknown"', html)
        self.assertIn('дата среза недоступна', html)
        self.assertNotIn('>FRESH<', html)
        self.assertNotIn('>STALE<', html)
