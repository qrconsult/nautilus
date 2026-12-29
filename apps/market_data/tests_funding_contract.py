"""F4-1 pure contract tests for FundingHistory (disposable/in-memory only)."""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
import math
import unittest

from apps.market_data import funding_contract as fc


def _aligned_event(hours):
    base = int(datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc).timestamp())
    step = int(hours) * 3600
    stamp = (base // step) * step
    return datetime.fromtimestamp(stamp, tz=dt_timezone.utc)


def _record(**overrides):
    hours = overrides.get("interval_hours", 8)
    try:
        event = _aligned_event(hours) if isinstance(hours, int) and not isinstance(hours, bool) and hours > 0 else _aligned_event(8)
    except Exception:
        event = _aligned_event(8)
    defaults = dict(
        pair="BTC/USDT:USDT",
        timestamp=event,
        event_time=event,
        collection_time=event + timedelta(minutes=1),
        rate=Decimal("0.0001"),
        interval_hours=8,
        status="OK",
        source_exchange="bybit",
        schema_ingestion_version="funding-contract-v1",
        reason_code=None,
        detail=None,
        is_legacy=None,
    )
    defaults.update(overrides)
    if "event_time" in overrides and "timestamp" not in overrides:
        defaults["timestamp"] = overrides["event_time"]
    return fc.FundingRecord(**defaults)


class FundingContractTests(unittest.TestCase):
    def test_supported_intervals_1_to_24_including_12_and_invalid_boundaries(self):
        for hours in range(1, 25):
            self.assertTrue(fc.is_supported_funding_interval_hours(hours), hours)
            record = _record(interval_hours=hours)
            result = fc.validate_funding_record(
                record, evaluation_time=record.event_time + timedelta(hours=1),
            )
            self.assertTrue(result.trusted, (hours, result.reasons))
        self.assertTrue(fc.is_supported_funding_interval_hours(12))
        for value in (0, 25, -1, True, False, "12", None, 12.0, 8.0):
            self.assertFalse(fc.is_supported_funding_interval_hours(value), value)
            result = fc.validate_funding_record(
                _record(interval_hours=value),
                evaluation_time=_aligned_event(8) + timedelta(hours=1),
            )
            self.assertFalse(result.trusted, value)
            self.assertIn(fc.REASON_INVALID_INTERVAL, result.reasons, value)

    def test_missing_interval_is_not_promoted_to_default_8(self):
        record = _record(interval_hours=None)
        result = fc.validate_funding_record(
            record, evaluation_time=record.event_time + timedelta(hours=1),
        )
        self.assertFalse(result.trusted)
        self.assertIn(fc.REASON_INVALID_INTERVAL, result.reasons)
        self.assertNotEqual(result.derived_state, fc.DERIVED_TRUSTED)

    def test_null_rate_and_explicit_zero_status_rules(self):
        event = _aligned_event(8)
        eval_time = event + timedelta(hours=1)
        zero_ok = fc.validate_funding_record(
            _record(rate=Decimal("0"), event_time=event), evaluation_time=eval_time,
        )
        self.assertTrue(zero_ok.trusted, zero_ok.reasons)
        self.assertTrue(zero_ok.status_ok)
        self.assertTrue(zero_ok.rate_valid)

        neg_ok = fc.validate_funding_record(
            _record(rate=Decimal("-0.0002"), event_time=event), evaluation_time=eval_time,
        )
        self.assertTrue(neg_ok.trusted, neg_ok.reasons)

        ok_null = fc.validate_funding_record(
            _record(rate=None, event_time=event), evaluation_time=eval_time,
        )
        self.assertFalse(ok_null.trusted)
        self.assertIn(fc.REASON_MISSING_RATE, ok_null.reasons)

        miss = fc.validate_funding_record(
            _record(status="MISSING", rate=None, event_time=None,
                    source_exchange=None, schema_ingestion_version=None,
                    reason_code="NO_DATA"),
            evaluation_time=eval_time,
        )
        self.assertFalse(miss.trusted)
        self.assertEqual(miss.derived_state, fc.DERIVED_MISSING)
        self.assertTrue(miss.rate_valid)
        self.assertIn(fc.REASON_STATUS_MISSING, miss.reasons)

        miss_zero = fc.validate_funding_record(
            _record(status="MISSING", rate=Decimal("0"), event_time=None,
                    source_exchange=None, schema_ingestion_version=None),
            evaluation_time=eval_time,
        )
        self.assertFalse(miss_zero.trusted)
        self.assertIn(fc.REASON_UNEXPECTED_RATE, miss_zero.reasons)

        err = fc.validate_funding_record(
            _record(status="ERROR", rate=None, event_time=None,
                    source_exchange=None, schema_ingestion_version=None,
                    reason_code="READ_ERROR"),
            evaluation_time=eval_time,
        )
        self.assertFalse(err.trusted)
        self.assertEqual(err.derived_state, fc.DERIVED_ERROR)
        self.assertTrue(err.rate_valid)
        self.assertIn(fc.REASON_STATUS_ERROR, err.reasons)

        err_rate = fc.validate_funding_record(
            _record(status="ERROR", rate=Decimal("0"), event_time=None,
                    source_exchange=None, schema_ingestion_version=None),
            evaluation_time=eval_time,
        )
        self.assertFalse(err_rate.trusted)
        self.assertIn(fc.REASON_UNEXPECTED_RATE, err_rate.reasons)

        for bad_rate in (Decimal("NaN"), Decimal("Infinity"), float("nan"),
                         float("inf"), True, "not-a-number"):
            result = fc.validate_funding_record(
                _record(rate=bad_rate, event_time=event), evaluation_time=eval_time,
            )
            self.assertFalse(result.trusted, bad_rate)
            self.assertIn(fc.REASON_INVALID_RATE, result.reasons, bad_rate)

    def test_five_element_provenance_and_timestamp_mirror_validation(self):
        event = _aligned_event(8)
        eval_time = event + timedelta(hours=1)
        cases = [
            (_record(event_time=None, timestamp=None), fc.REASON_MISSING_EVENT_TIME),
            (_record(collection_time=None), fc.REASON_MISSING_COLLECTION_TIME),
            (_record(source_exchange=None), fc.REASON_MISSING_SOURCE_EXCHANGE),
            (_record(source_exchange=""), fc.REASON_INVALID_SOURCE_EXCHANGE),
            (_record(source_exchange="x" * 33), fc.REASON_INVALID_SOURCE_EXCHANGE),
            (_record(status=None), fc.REASON_INVALID_STATUS),
            (_record(status="UNKNOWN"), fc.REASON_INVALID_STATUS),
            (_record(schema_ingestion_version=None), fc.REASON_MISSING_SCHEMA_VERSION),
            (_record(schema_ingestion_version="funding-contract-v0"), fc.REASON_INVALID_SCHEMA_VERSION),
            (_record(timestamp=event + timedelta(hours=1)), fc.REASON_TS_MIRROR_MISMATCH),
        ]
        for record, reason in cases:
            result = fc.validate_funding_record(record, evaluation_time=eval_time)
            self.assertFalse(result.trusted, reason)
            self.assertIn(reason, result.reasons, (reason, result.reasons))
            self.assertFalse(result.provenance_complete)

    def test_naive_non_utc_and_future_timestamps_fail_closed(self):
        event = _aligned_event(8)
        eval_time = event + timedelta(hours=1)
        naive_event = event.replace(tzinfo=None)
        non_utc = event.astimezone(dt_timezone(timedelta(hours=3)))
        cases = [
            (_record(event_time=naive_event, timestamp=naive_event), eval_time, fc.REASON_NAIVE_EVENT_TIME),
            (_record(collection_time=event.replace(tzinfo=None)), eval_time, fc.REASON_NAIVE_COLLECTION_TIME),
            (_record(event_time=non_utc, timestamp=non_utc), eval_time, fc.REASON_EVENT_TIME_NOT_UTC),
            (_record(collection_time=non_utc + timedelta(minutes=1)), eval_time, fc.REASON_COLLECTION_TIME_NOT_UTC),
            (_record(event_time=event + timedelta(hours=5), timestamp=event + timedelta(hours=5)),
             eval_time, fc.REASON_FUTURE_TIMESTAMP),
            (_record(event_time=event), None, fc.REASON_MISSING_EVALUATION_TIME),
            (_record(event_time=event), event.replace(tzinfo=None), fc.REASON_INVALID_EVALUATION_TIME),
            (_record(event_time=event), non_utc, fc.REASON_INVALID_EVALUATION_TIME),
        ]
        for record, evaluation, reason in cases:
            result = fc.validate_funding_record(record, evaluation_time=evaluation)
            self.assertFalse(result.trusted, reason)
            self.assertIn(reason, result.reasons, (reason, result.reasons))
        future = fc.validate_funding_record(
            _record(event_time=event + timedelta(hours=5), timestamp=event + timedelta(hours=5)),
            evaluation_time=eval_time,
        )
        self.assertTrue(future.future)
        self.assertIsNone(future.score)
        self.assertEqual(future.score_state, fc.SCORE_STATE_UNAVAILABLE)

    def test_legacy_rows_are_untrusted_and_never_promoted(self):
        event = _aligned_event(8)
        for interval in (8, 12, 1, 24):
            record = fc.FundingRecord(
                pair="BTC/USDT:USDT",
                timestamp=event,
                event_time=None,
                collection_time=None,
                rate=Decimal("0"),
                interval_hours=interval,
                status=None,
                source_exchange=None,
                schema_ingestion_version=None,
            )
            self.assertTrue(fc.is_legacy_funding_record(record))
            result = fc.validate_funding_record(record, evaluation_time=event)
            self.assertFalse(result.trusted)
            self.assertEqual(result.derived_state, fc.DERIVED_LEGACY_UNTRUSTED)
            self.assertTrue(result.legacy)
            self.assertIn(fc.REASON_LEGACY_ROW, result.reasons)
            self.assertIsNone(result.score)
            self.assertEqual(result.score_state, fc.SCORE_STATE_UNAVAILABLE)

    def test_series_interval_12_contiguous_is_trusted(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        records = [
            _record(event_time=start, timestamp=start, interval_hours=12),
            _record(event_time=start + timedelta(hours=12),
                    timestamp=start + timedelta(hours=12), interval_hours=12),
            _record(event_time=start + timedelta(hours=24),
                    timestamp=start + timedelta(hours=24), interval_hours=12),
        ]
        result = fc.evaluate_funding_series(
            records, evaluation_time=start + timedelta(hours=25),
        )
        self.assertTrue(result.trusted, result.reasons)
        self.assertEqual(result.derived_state, fc.DERIVED_TRUSTED)
        self.assertEqual(result.unique_events, 3)
        self.assertEqual(result.expected_events, 3)
        self.assertEqual(result.missing_events, 0)
        self.assertEqual(result.coverage_pct, 100.0)
        self.assertEqual(result.duplicates, 0)
        self.assertEqual(result.reasons, ())

    def test_series_duplicates_reported_separately_and_do_not_boost_coverage(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        clean = [
            _record(event_time=start, timestamp=start, interval_hours=12),
            _record(event_time=start + timedelta(hours=12),
                    timestamp=start + timedelta(hours=12), interval_hours=12),
        ]
        dup = clean + [clean[1]]
        clean_result = fc.evaluate_funding_series(
            clean, evaluation_time=start + timedelta(hours=13),
        )
        dup_result = fc.evaluate_funding_series(
            dup, evaluation_time=start + timedelta(hours=13),
        )
        self.assertTrue(clean_result.trusted)
        self.assertFalse(dup_result.trusted)
        self.assertEqual(dup_result.duplicates, 1)
        self.assertEqual(dup_result.unique_events, clean_result.unique_events)
        self.assertEqual(dup_result.expected_events, clean_result.expected_events)
        self.assertEqual(dup_result.coverage_pct, clean_result.coverage_pct)
        self.assertIn(fc.REASON_DUPLICATES, dup_result.reasons)
        self.assertNotEqual(dup_result.derived_state, fc.DERIVED_TRUSTED)

    def test_series_gap_reports_incomplete_and_missing_count(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        records = [
            _record(event_time=start, timestamp=start, interval_hours=12),
            _record(event_time=start + timedelta(hours=24),
                    timestamp=start + timedelta(hours=24), interval_hours=12),
        ]
        result = fc.evaluate_funding_series(
            records, evaluation_time=start + timedelta(hours=25),
        )
        self.assertFalse(result.trusted)
        self.assertEqual(result.derived_state, fc.DERIVED_INCOMPLETE)
        self.assertEqual(result.expected_events, 3)
        self.assertEqual(result.missing_events, 1)
        self.assertLess(result.coverage_pct, 100.0)
        self.assertEqual(result.gap_count, 1)
        self.assertIn(fc.REASON_GAPS, result.reasons)

    def test_series_off_grid_and_future_report_not_available(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        off = start + timedelta(hours=1)
        off_records = [
            _record(event_time=off, timestamp=off, interval_hours=12),
            _record(event_time=off + timedelta(hours=12),
                    timestamp=off + timedelta(hours=12), interval_hours=12),
        ]
        off_result = fc.evaluate_funding_series(
            off_records, evaluation_time=start + timedelta(hours=14),
        )
        self.assertFalse(off_result.trusted)
        self.assertTrue(off_result.off_grid)
        self.assertEqual(off_result.expected_events, fc.NOT_AVAILABLE)
        self.assertEqual(off_result.missing_events, fc.NOT_AVAILABLE)
        self.assertEqual(off_result.coverage_pct, fc.NOT_AVAILABLE)
        self.assertIn(fc.REASON_OFF_GRID, off_result.reasons)
        self.assertEqual(off_result.derived_state, fc.DERIVED_INCOMPLETE)

        future_records = [
            _record(event_time=start, timestamp=start, interval_hours=12),
            _record(event_time=start + timedelta(hours=12),
                    timestamp=start + timedelta(hours=12), interval_hours=12),
        ]
        future_result = fc.evaluate_funding_series(
            future_records, evaluation_time=start + timedelta(hours=1),
        )
        self.assertFalse(future_result.trusted)
        self.assertEqual(future_result.future_events, 1)
        self.assertIn(fc.REASON_FUTURE_TIMESTAMP, future_result.reasons)
        self.assertEqual(future_result.expected_events, fc.NOT_AVAILABLE)
        self.assertEqual(future_result.coverage_pct, fc.NOT_AVAILABLE)
        self.assertEqual(future_result.derived_state, fc.DERIVED_INCOMPLETE)

    def test_series_stale_fails_closed(self):
        old = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
        record = _record(event_time=old, timestamp=old, interval_hours=8,
                         collection_time=old + timedelta(minutes=1))
        result = fc.evaluate_funding_series(
            [record], evaluation_time=old + timedelta(days=3),
        )
        self.assertFalse(result.trusted)
        self.assertTrue(result.stale)
        self.assertIn(fc.REASON_STALE_FUNDING, result.reasons)
        self.assertNotEqual(result.derived_state, fc.DERIVED_TRUSTED)

    def test_series_zero_denominator_coverage_not_available(self):
        result = fc.evaluate_funding_series([], evaluation_time=datetime.now(dt_timezone.utc))
        self.assertFalse(result.trusted)
        self.assertEqual(result.expected_events, fc.NOT_AVAILABLE)
        self.assertEqual(result.missing_events, fc.NOT_AVAILABLE)
        self.assertEqual(result.coverage_pct, fc.NOT_AVAILABLE)
        self.assertIn(fc.REASON_ZERO_DENOMINATOR, result.reasons)
        self.assertIsNone(result.score)
        self.assertEqual(result.score_state, fc.SCORE_STATE_UNAVAILABLE)

    def test_series_mixed_status_legacy_and_error_never_trusted(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        records = [
            _record(event_time=start, timestamp=start, interval_hours=8),
            _record(event_time=None, timestamp=start + timedelta(hours=8),
                    interval_hours=8, status="MISSING", rate=None,
                    source_exchange=None, schema_ingestion_version=None,
                    reason_code="NO_DATA"),
            _record(event_time=None, timestamp=start + timedelta(hours=16),
                    interval_hours=8, status="ERROR", rate=None,
                    source_exchange=None, schema_ingestion_version=None,
                    reason_code="READ_ERROR"),
            fc.FundingRecord(
                pair="BTC/USDT:USDT", timestamp=start + timedelta(hours=24),
                event_time=None, collection_time=None, rate=Decimal("0"),
                interval_hours=8, status=None, source_exchange=None,
                schema_ingestion_version=None,
            ),
        ]
        result = fc.evaluate_funding_series(
            records, evaluation_time=start + timedelta(hours=25),
        )
        self.assertFalse(result.trusted)
        self.assertEqual(result.status_counts.get("OK"), 1)
        self.assertEqual(result.status_counts.get("MISSING"), 1)
        self.assertEqual(result.status_counts.get("ERROR"), 1)
        self.assertEqual(result.legacy_records, 1)
        self.assertIn(fc.REASON_LEGACY_ROW, result.reasons)
        self.assertIn(fc.REASON_STATUS_MISSING, result.reasons)
        self.assertIn(fc.REASON_STATUS_ERROR, result.reasons)
        self.assertNotEqual(result.derived_state, fc.DERIVED_TRUSTED)

    def test_series_mixed_scope_is_rejected(self):
        start = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
        records = [
            _record(pair="BTC/USDT:USDT", event_time=start, timestamp=start, interval_hours=8),
            _record(pair="ETH/USDT:USDT", event_time=start + timedelta(hours=8),
                    timestamp=start + timedelta(hours=8), interval_hours=8),
        ]
        result = fc.evaluate_funding_series(
            records, evaluation_time=start + timedelta(hours=9),
        )
        self.assertFalse(result.trusted)
        self.assertIn(fc.REASON_MIXED_SCOPE, result.reasons)
