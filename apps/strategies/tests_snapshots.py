from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric
from apps.market_data.quality import fetch_latest_metrics_for_pairs
from apps.strategies.models import RadarSnapshot


class RadarSnapshotModelAndBatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('snap_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        self.eth = TradingPair.objects.create(
            exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT',
        )

    def test_radar_snapshot_unique_constraint(self):
        snap = RadarSnapshot.objects.create(
            account=self.account,
            pair=self.btc,
            strategy_mode='AUTO',
            action='LONG',
            timeframe='4h',
        )
        self.assertEqual(snap.has_candles, False)
        self.assertEqual(snap.scan_payload, {})
        with self.assertRaises(IntegrityError):
            RadarSnapshot.objects.create(
                account=self.account,
                pair=self.btc,
                strategy_mode='AUTO',
                action='SHORT',
                timeframe='1h',
            )

    def test_fetch_latest_metrics_for_pairs_batches_and_picks_newest_timestamp(self):
        now = timezone.now()
        DerivativesMetric.objects.create(
            pair=self.btc,
            mark_price=Decimal('90000'),
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000'),
            timestamp=now - timedelta(minutes=10),
        )
        newest_btc = DerivativesMetric.objects.create(
            pair=self.btc,
            mark_price=Decimal('91000'),
            funding_rate=Decimal('0.0002'),
            open_interest=Decimal('1100'),
            timestamp=now,
        )
        with self.assertNumQueries(2):
            result = fetch_latest_metrics_for_pairs([self.btc, self.eth])
        self.assertEqual(result[self.btc.id].id, newest_btc.id)
        self.assertNotIn(self.eth.id, result)

    def test_fetch_latest_metrics_for_pairs_empty_returns_empty_with_zero_queries(self):
        with self.assertNumQueries(0):
            self.assertEqual(fetch_latest_metrics_for_pairs([]), {})
