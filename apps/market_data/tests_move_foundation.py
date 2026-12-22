import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase, TestCase

from apps.exchanges.models import ExchangeAccount


class MoveFoundationModelTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(pk=1, name='Test', exchange_id='bybit')

    def event(self, **kwargs):
        from apps.market_data.models import MoveEvent
        defaults = dict(
            account=self.account, symbol='TEST/USDT:USDT',
            alerted_at=datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc),
            stage='early', evidence={'reason': 'old'}, observation={'status': 'thin'},
            control_symbol='CTRL/USDT:USDT', control={'status': 'miss'}, finished=True,
        )
        defaults.update(kwargs)
        return MoveEvent.objects.create(**defaults)

    def test_new_event_has_uuid_algorithm_and_version(self):
        event = self.event()
        self.assertIsInstance(event.event_id, uuid.UUID)
        self.assertEqual(event.algorithm, 'PRICE_MOMENTUM_V1')
        self.assertEqual(event.model_version, 'v1')
        second = self.event(symbol='SECOND/USDT:USDT')
        self.assertNotEqual(event.event_id, second.event_id)

    def test_existing_payload_is_not_rewritten_by_new_fields(self):
        evidence = {'reason': 'old', 'depth_usd': 123.0}
        observation = {'status': 'thin', 'thin_exit': True}
        control = {'status': 'miss'}
        event = self.event(evidence=evidence, observation=observation, control=control)
        event.refresh_from_db()
        self.assertEqual(event.evidence, evidence)
        self.assertEqual(event.observation, observation)
        self.assertEqual(event.control, control)
        self.assertEqual(event.observation['status'], 'thin')

    def test_feature_snapshot_allows_pre_signal_rows(self):
        from apps.market_data.models import MoveFeatureSnapshot
        snap = MoveFeatureSnapshot.objects.create(
            event=None, account=self.account, symbol='TEST/USDT:USDT',
            algorithm='PRE_PUMP_V1', model_version='v1',
            captured_at=datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc),
            window='1s', features={'volume_ratio': 3.2, 'cvd_growth': 0.4},
            quality={'valid': True}, sequence=123456,
        )
        self.assertIsNone(snap.event)
        self.assertEqual(snap.features['volume_ratio'], 3.2)
        self.assertEqual(snap.sequence, 123456)

    def test_book_snapshot_keeps_metadata_and_invalid_reason(self):
        from apps.market_data.models import MoveBookSnapshot
        snap = MoveBookSnapshot.objects.create(
            event=None, account=self.account, symbol='TEST/USDT:USDT',
            algorithm='PRICE_MOMENTUM_V1', model_version='v1',
            exchange_timestamp=datetime(2026, 12, 22, 20, 0, 0, tzinfo=timezone.utc),
            received_at=datetime(2026, 12, 22, 20, 0, 1, tzinfo=timezone.utc),
            sequence=100, update_id=101, snapshot_type='REST_SNAPSHOT',
            is_valid=False, invalid_reason='sequence gap',
            bids=[[99, 2]], asks=[[101, 3]],
        )
        self.assertFalse(snap.is_valid)
        self.assertEqual(snap.invalid_reason, 'sequence gap')
        self.assertEqual(snap.bids, [[99, 2]])
        self.assertEqual(snap.update_id, 101)

    def test_execution_model_has_sql_metrics_and_status(self):
        from apps.market_data.models import MoveExecution
        event = self.event()
        execution = MoveExecution.objects.create(
            event=event, execution_status='EXECUTABLE', notional_usd=Decimal('100'),
            quantity=Decimal('1'), entry_vwap=Decimal('100'), exit_vwap=Decimal('102'),
            entry_available_usd=Decimal('200'), exit_available_usd=Decimal('200'),
            entry_slippage_bps=Decimal('0'), exit_slippage_bps=Decimal('0'),
            fees_usd=Decimal('0.1'), funding_usd=Decimal('0'),
            net_pnl_usd=Decimal('1.9'), diagnostics={'levels': 2},
        )
        self.assertEqual(execution.execution_status, 'EXECUTABLE')
        self.assertEqual(execution.net_pnl_usd, Decimal('1.9'))
        self.assertEqual(execution.diagnostics['levels'], 2)


class OrderbookExecutionTests(SimpleTestCase):
    def book(self, bids=None, asks=None, received=None, valid=True, reason='', **extra):
        return {
            'bids': bids if bids is not None else [['99', '1'], ['98', '2']],
            'asks': asks if asks is not None else [['100', '1'], ['101', '2']],
            'received_at': received or datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc),
            'exchange_timestamp': datetime(2026, 12, 22, 19, 59, 59, tzinfo=timezone.utc),
            'is_valid': valid, 'invalid_reason': reason,
            'sequence': 1, 'update_id': 2, **extra,
        }

    def evaluate(self, **kwargs):
        from apps.market_data.orderbook_execution import evaluate_execution
        options = dict(
            now=datetime(2026, 12, 22, 20, 0, 1, tzinfo=timezone.utc),
            fee_bps=Decimal('0'), funding_usd=Decimal('0'),
        )
        options.update(kwargs)
        return evaluate_execution(options.pop('book'), **options)

    def test_full_entry_and_exit_are_executable_with_vwap(self):
        from apps.market_data.orderbook_execution import evaluate_execution
        book = self.book(
            bids=[['99', '1'], ['98', '2']],
            asks=[['100', '0.5'], ['101', '1']],
        )
        result = evaluate_execution(
            book, now=datetime(2026, 12, 22, 20, 0, 1, tzinfo=timezone.utc),
            fee_bps=Decimal('0'), funding_usd=Decimal('0'),
        )
        self.assertEqual(result['execution_status'], 'EXECUTABLE')
        self.assertEqual(result['entry_available_usd'], Decimal('50'))
        self.assertGreater(result['entry_vwap'], Decimal('100'))
        self.assertGreater(result['entry_slippage_bps'], Decimal('0'))
        self.assertEqual(result['exit_slippage_bps'], Decimal('0'))
        self.assertIsNotNone(result['net_pnl_usd'])

    def test_fees_and_funding_reduce_net_pnl(self):
        result = self.evaluate(
            book=self.book(), fee_bps=Decimal('5'), funding_usd=Decimal('0.25'),
        )
        self.assertEqual(result['execution_status'], 'EXECUTABLE')
        self.assertLess(result['net_pnl_usd'], Decimal('0'))

    def test_insufficient_entry_liquidity_is_not_executable(self):
        result = self.evaluate(book=self.book(asks=[['100', '0.5']]))
        self.assertEqual(result['execution_status'], 'NOT_EXECUTABLE')
        self.assertEqual(result['invalid_reason'], 'insufficient_entry_liquidity')
        self.assertIsNone(result['net_pnl_usd'])

    def test_partial_exit_is_marked_partial(self):
        result = self.evaluate(book=self.book(
            bids=[['99', '0.2']], asks=[['100', '2']],
        ))
        self.assertEqual(result['execution_status'], 'PARTIALLY_EXECUTABLE')
        self.assertEqual(result['invalid_reason'], 'insufficient_exit_liquidity')

    def test_invalid_crossed_or_empty_book(self):
        crossed = self.evaluate(book=self.book(bids=[['100', '1']], asks=[['100', '1']]))
        self.assertEqual(crossed['execution_status'], 'INVALID_BOOK')
        empty = self.evaluate(book=None)
        self.assertEqual(empty['execution_status'], 'PENDING')
        invalid = self.evaluate(book=self.book(valid=False, reason='bad sequence'))
        self.assertEqual(invalid['execution_status'], 'INVALID_BOOK')
        self.assertEqual(invalid['invalid_reason'], 'bad sequence')

    def test_stale_book_is_rejected(self):
        old = datetime(2026, 12, 22, 19, 59, 40, tzinfo=timezone.utc)
        result = self.evaluate(book=self.book(received=old), max_age_seconds=5)
        self.assertEqual(result['execution_status'], 'STALE_BOOK')

    def test_statuses_and_no_side_effects(self):
        from apps.market_data.orderbook_execution import EXECUTION_STATUSES
        self.assertEqual(set(EXECUTION_STATUSES), {
            'EXECUTABLE', 'PARTIALLY_EXECUTABLE', 'NOT_EXECUTABLE',
            'INVALID_BOOK', 'STALE_BOOK', 'PENDING',
        })
        before = self.book()
        self.evaluate(book=before)
        self.assertEqual(before['bids'], [['99', '1'], ['98', '2']])
