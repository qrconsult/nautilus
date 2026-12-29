"""F5-1 pure contract tests for manual research OI history (in-memory only)."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
import unittest

from apps.market_data import oi_contract as oc


START = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)


def _record(**overrides):
    defaults = dict(
        pair="BTC/USDT:USDT",
        timestamp=START,
        event_time=START,
        collection_time=START + timedelta(minutes=5),
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        status="OK",
        source_exchange="bybit",
        schema_ingestion_version="oi-history-contract-v1",
        reason_code=None,
        detail=None,
        is_legacy=None,
    )
    defaults.update(overrides)
    if "event_time" in overrides and "timestamp" not in overrides:
        defaults["timestamp"] = overrides["event_time"]
    return oc.OIRecord(**defaults)


def _observation(**overrides):
    values = dict(
        event_time=None,
        timestamp=START,
        collection_time=START + timedelta(minutes=5),
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        source_exchange=None,
        schema_ingestion_version=None,
        status="MISSING",
        reason_code="NO_DATA",
    )
    values.update(overrides)
    if overrides.get("event_time") is not None and "timestamp" not in overrides:
        values["timestamp"] = overrides["event_time"]
    return _record(**values)


class OIContractTests(unittest.TestCase):
    def test_flags_manual_research_only_and_never_continuous_oi_claim(self):
        record = _record()
        validation = oc.validate_oi_record(
            record, evaluation_time=START + timedelta(hours=1),
        )
        self.assertTrue(validation.manual_research_only)
        self.assertFalse(validation.continuous_oi_claimed)
        series = oc.evaluate_oi_series(
            [record], evaluation_time=START + timedelta(hours=1),
            expected_step_hours=8,
        )
        self.assertTrue(series.manual_research_only)
        self.assertFalse(series.continuous_oi_claimed)
        self.assertTrue(oc.MANUAL_RESEARCH_ONLY)
        self.assertFalse(oc.CONTINUOUS_OI_CLAIMED)

    def test_trusted_ok_record_and_explicit_zero_allowed(self):
        eval_time = START + timedelta(hours=1)
        result = oc.validate_oi_record(_record(), evaluation_time=eval_time)
        self.assertTrue(result.trusted, result.reasons)
        self.assertEqual(result.derived_state, oc.DERIVED_TRUSTED)
        self.assertEqual(result.reasons, ())
        self.assertTrue(result.provenance_complete)
        self.assertTrue(result.status_ok)
        self.assertTrue(result.value_valid)
        self.assertTrue(result.event_time_valid)
        self.assertTrue(result.collection_time_valid)
        self.assertFalse(result.future_event)
        self.assertFalse(result.future_collection)
        self.assertFalse(result.stale)
        self.assertFalse(result.legacy)
        self.assertIsNone(result.score)
        self.assertEqual(result.score_state, oc.SCORE_STATE_UNAVAILABLE)

        for zero_value in (Decimal("0"), 0, 0.0):
            zero = oc.validate_oi_record(
                _record(
                    open_interest=zero_value,
                    open_interest_usd=Decimal("0"),
                    mark_price=Decimal("0"),
                ),
                evaluation_time=eval_time,
            )
            self.assertTrue(zero.trusted, (zero_value, zero.reasons))
            self.assertTrue(zero.value_valid)

    def test_ok_null_open_interest_and_invalid_values_rejected(self):
        eval_time = START + timedelta(hours=1)
        missing = oc.validate_oi_record(
            _record(open_interest=None), evaluation_time=eval_time,
        )
        self.assertFalse(missing.trusted)
        self.assertIn(oc.REASON_MISSING_OPEN_INTEREST, missing.reasons)
        self.assertFalse(missing.value_valid)

        for bad in ("100", True, Decimal("NaN"), Decimal("Infinity"),
                    float("nan"), float("inf"), Decimal("-1")):
            result = oc.validate_oi_record(
                _record(open_interest=bad), evaluation_time=eval_time,
            )
            self.assertFalse(result.trusted, bad)
            self.assertIn(oc.REASON_INVALID_VALUE, result.reasons, bad)
            self.assertFalse(result.value_valid)

        for optional in (
            dict(open_interest_usd="bad"),
            dict(open_interest_usd=Decimal("-1")),
            dict(mark_price=Decimal("NaN")),
            dict(mark_price=Decimal("-2")),
        ):
            result = oc.validate_oi_record(
                _record(**optional), evaluation_time=eval_time,
            )
            self.assertFalse(result.trusted, optional)
            self.assertIn(oc.REASON_INVALID_VALUE, result.reasons, optional)

        ok_null_optional = oc.validate_oi_record(
            _record(open_interest_usd=None, mark_price=None),
            evaluation_time=eval_time,
        )
        self.assertTrue(ok_null_optional.trusted, ok_null_optional.reasons)

    def test_missing_and_error_observations_require_null_values(self):
        eval_time = START + timedelta(hours=1)
        for status, reason in (
            ("MISSING", oc.REASON_STATUS_MISSING),
            ("ERROR", oc.REASON_STATUS_ERROR),
        ):
            clean = oc.validate_oi_record(
                _observation(status=status), evaluation_time=eval_time,
            )
            self.assertFalse(clean.trusted)
            self.assertEqual(clean.derived_state, status)
            self.assertEqual(clean.reasons, (reason,))
            self.assertTrue(clean.value_valid)
            self.assertFalse(clean.legacy)
            self.assertFalse(clean.provenance_complete)
            for field in ("open_interest", "open_interest_usd", "mark_price"):
                bad = oc.validate_oi_record(
                    _observation(status=status, **{field: Decimal("0")}),
                    evaluation_time=eval_time,
                )
                self.assertFalse(bad.trusted, (status, field))
                self.assertIn(oc.REASON_UNEXPECTED_VALUE, bad.reasons)
                self.assertFalse(bad.value_valid)

        clean_with_provenance = oc.validate_oi_record(
            _observation(
                status="MISSING",
                event_time=START,
                source_exchange="bybit",
                schema_ingestion_version="oi-history-contract-v1",
            ),
            evaluation_time=eval_time,
        )
        self.assertFalse(clean_with_provenance.trusted)
        self.assertEqual(clean_with_provenance.derived_state, oc.DERIVED_MISSING)
        self.assertEqual(clean_with_provenance.reasons, (oc.REASON_STATUS_MISSING,))

    def test_legacy_rows_untrusted_and_not_promoted(self):
        for value in (Decimal("0"), Decimal("100.5")):
            legacy = oc.OIRecord(
                pair="BTC/USDT:USDT",
                timestamp=START,
                event_time=None,
                collection_time=None,
                open_interest=value,
                open_interest_usd=Decimal("10000"),
                mark_price=Decimal("100"),
                status=None,
                source_exchange=None,
                schema_ingestion_version=None,
            )
            self.assertTrue(oc.is_legacy_oi_record(legacy))
            result = oc.validate_oi_record(
                legacy, evaluation_time=START + timedelta(hours=1),
            )
            self.assertFalse(result.trusted)
            self.assertEqual(result.derived_state, oc.DERIVED_LEGACY_UNTRUSTED)
            self.assertEqual(result.reasons, (oc.REASON_LEGACY_ROW,))
            self.assertTrue(result.legacy)
            self.assertFalse(result.value_valid)
            self.assertIsNone(result.score)
            self.assertEqual(result.score_state, oc.SCORE_STATE_UNAVAILABLE)
            self.assertTrue(result.manual_research_only)
            self.assertFalse(result.continuous_oi_claimed)

    def test_missing_invalid_provenance_timestamps_and_status(self):
        eval_time = START + timedelta(hours=1)
        wrong_tz = dt_timezone(timedelta(hours=3))
        cases = [
            ("eval_missing", dict(), None, oc.REASON_MISSING_EVALUATION_TIME),
            ("eval_naive", dict(), datetime(2026, 1, 2, 1, 0), oc.REASON_INVALID_EVALUATION_TIME),
            ("eval_non_utc", dict(), datetime(2026, 1, 2, 4, 0, tzinfo=wrong_tz), oc.REASON_INVALID_EVALUATION_TIME),
            ("status_none", dict(status=None), eval_time, oc.REASON_INVALID_STATUS),
            ("status_bad", dict(status="BROKEN"), eval_time, oc.REASON_INVALID_STATUS),
            ("event_missing", dict(event_time=None), eval_time, oc.REASON_MISSING_EVENT_TIME),
            ("event_naive", dict(event_time=datetime(2026, 1, 2, 0, 0)), eval_time, oc.REASON_NAIVE_EVENT_TIME),
            ("event_non_utc", dict(event_time=datetime(2026, 1, 2, 3, 0, tzinfo=wrong_tz)), eval_time, oc.REASON_EVENT_TIME_NOT_UTC),
            ("mirror_mismatch", dict(timestamp=START + timedelta(minutes=1)), eval_time, oc.REASON_TS_MIRROR_MISMATCH),
            ("collection_missing", dict(collection_time=None), eval_time, oc.REASON_MISSING_COLLECTION_TIME),
            ("collection_naive", dict(collection_time=datetime(2026, 1, 2, 0, 5)), eval_time, oc.REASON_NAIVE_COLLECTION_TIME),
            ("collection_non_utc", dict(collection_time=datetime(2026, 1, 2, 3, 5, tzinfo=wrong_tz)), eval_time, oc.REASON_COLLECTION_TIME_NOT_UTC),
            ("source_missing", dict(source_exchange=None), eval_time, oc.REASON_MISSING_SOURCE_EXCHANGE),
            ("source_empty", dict(source_exchange=""), eval_time, oc.REASON_INVALID_SOURCE_EXCHANGE),
            ("source_padded", dict(source_exchange=" bybit "), eval_time, oc.REASON_INVALID_SOURCE_EXCHANGE),
            ("source_long", dict(source_exchange="x" * 33), eval_time, oc.REASON_INVALID_SOURCE_EXCHANGE),
            ("version_missing", dict(schema_ingestion_version=None), eval_time, oc.REASON_MISSING_SCHEMA_VERSION),
            ("version_wrong", dict(schema_ingestion_version="funding-contract-v1"), eval_time, oc.REASON_INVALID_SCHEMA_VERSION),
            ("future_event", dict(
                event_time=START + timedelta(hours=2),
                timestamp=START + timedelta(hours=2),
                collection_time=START + timedelta(hours=2, minutes=5),
            ), eval_time, oc.REASON_FUTURE_EVENT_TIMESTAMP),
            ("future_collection", dict(
                collection_time=eval_time + timedelta(seconds=1),
            ), eval_time, oc.REASON_FUTURE_COLLECTION_TIMESTAMP),
        ]
        for label, overrides, ev_time, expected in cases:
            result = oc.validate_oi_record(
                _record(**overrides), evaluation_time=ev_time,
            )
            self.assertFalse(result.trusted, label)
            self.assertIn(expected, result.reasons, (label, result.reasons))
            self.assertNotEqual(result.derived_state, oc.DERIVED_TRUSTED)

    def test_future_event_and_collection_flags(self):
        eval_time = START + timedelta(hours=1)
        future_event = oc.validate_oi_record(
            _record(
                event_time=START + timedelta(hours=2),
                timestamp=START + timedelta(hours=2),
                collection_time=START + timedelta(minutes=30),
            ),
            evaluation_time=eval_time,
        )
        self.assertTrue(future_event.future_event)
        self.assertFalse(future_event.future_collection)
        self.assertFalse(future_event.trusted)
        self.assertEqual(future_event.derived_state, oc.DERIVED_INCOMPLETE)
        self.assertIn(oc.REASON_FUTURE_EVENT_TIMESTAMP, future_event.reasons)

        future_collection = oc.validate_oi_record(
            _record(collection_time=eval_time + timedelta(seconds=1)),
            evaluation_time=eval_time,
        )
        self.assertTrue(future_collection.future_collection)
        self.assertFalse(future_collection.future_event)
        self.assertFalse(future_collection.trusted)
        self.assertEqual(future_collection.derived_state, oc.DERIVED_INCOMPLETE)
        self.assertIn(oc.REASON_FUTURE_COLLECTION_TIMESTAMP, future_collection.reasons)

    def test_series_trusted_with_explicit_grid_and_no_continuous_claim_without_grid(self):
        events = [START, START + timedelta(hours=8), START + timedelta(hours=16)]
        records = [
            _record(
                event_time=event,
                timestamp=event,
                collection_time=event + timedelta(minutes=5),
            )
            for event in events
        ]
        eval_time = START + timedelta(hours=17)
        with_grid = oc.evaluate_oi_series(
            records, evaluation_time=eval_time, expected_step_hours=8,
        )
        self.assertTrue(with_grid.trusted, with_grid.reasons)
        self.assertEqual(with_grid.derived_state, oc.DERIVED_TRUSTED)
        self.assertEqual(with_grid.reasons, ())
        self.assertEqual(with_grid.unique_events, 3)
        self.assertEqual(with_grid.expected_events, 3)
        self.assertEqual(with_grid.missing_events, 0)
        self.assertEqual(with_grid.coverage_pct, 100.0)
        self.assertEqual(with_grid.gap_count, 0)
        self.assertTrue(with_grid.grid_policy_supplied)
        self.assertEqual(with_grid.grid_step_hours, 8.0)
        self.assertEqual(with_grid.max_age_hours, 24.0)
        self.assertAlmostEqual(with_grid.oi_age_hours, 1.0)
        self.assertEqual(with_grid.last_event_timestamp, events[-1])
        self.assertTrue(with_grid.manual_research_only)
        self.assertFalse(with_grid.continuous_oi_claimed)

        no_grid = oc.evaluate_oi_series(records, evaluation_time=eval_time)
        self.assertTrue(no_grid.trusted, no_grid.reasons)
        self.assertFalse(no_grid.grid_policy_supplied)
        self.assertIsNone(no_grid.grid_step_hours)
        self.assertEqual(no_grid.expected_events, oc.NOT_AVAILABLE)
        self.assertEqual(no_grid.missing_events, oc.NOT_AVAILABLE)
        self.assertEqual(no_grid.coverage_pct, oc.NOT_AVAILABLE)
        self.assertEqual(no_grid.gap_count, 0)
        self.assertTrue(no_grid.manual_research_only)
        self.assertFalse(no_grid.continuous_oi_claimed)

    def test_series_stale_and_explicit_max_age_policy(self):
        record = _record()
        stale = oc.evaluate_oi_series(
            [record], evaluation_time=START + timedelta(hours=24, seconds=1),
            expected_step_hours=8,
        )
        self.assertFalse(stale.trusted)
        self.assertTrue(stale.stale)
        self.assertEqual(stale.derived_state, oc.DERIVED_STALE)
        self.assertIn(oc.REASON_STALE_OI, stale.reasons)
        self.assertEqual(stale.max_age_hours, 24.0)

        fresh_boundary = oc.evaluate_oi_series(
            [record], evaluation_time=START + timedelta(hours=24),
        )
        self.assertTrue(fresh_boundary.trusted, fresh_boundary.reasons)
        self.assertFalse(fresh_boundary.stale)

        policy_stale = oc.evaluate_oi_series(
            [record], evaluation_time=START + timedelta(hours=3),
            max_age_hours=2,
        )
        self.assertFalse(policy_stale.trusted)
        self.assertTrue(policy_stale.stale)
        self.assertIn(oc.REASON_STALE_OI, policy_stale.reasons)
        self.assertEqual(policy_stale.max_age_hours, 2.0)

        policy_fresh = oc.evaluate_oi_series(
            [record], evaluation_time=START + timedelta(hours=3),
            max_age_hours=10,
        )
        self.assertTrue(policy_fresh.trusted, policy_fresh.reasons)
        self.assertFalse(policy_fresh.stale)

    def test_series_future_off_grid_gaps_duplicates_and_zero_denominator(self):
        eval_time = START + timedelta(hours=17)
        future_record = _record(
            event_time=START + timedelta(hours=20),
            timestamp=START + timedelta(hours=20),
            collection_time=START + timedelta(hours=20, minutes=5),
        )
        future = oc.evaluate_oi_series(
            [future_record], evaluation_time=eval_time, expected_step_hours=8,
        )
        self.assertFalse(future.trusted)
        self.assertEqual(future.future_events, 1)
        self.assertIn(oc.REASON_FUTURE_EVENT_TIMESTAMP, future.reasons)
        self.assertEqual(future.expected_events, oc.NOT_AVAILABLE)
        self.assertEqual(future.coverage_pct, oc.NOT_AVAILABLE)

        future_collection = oc.evaluate_oi_series(
            [_record(collection_time=eval_time + timedelta(seconds=1))],
            evaluation_time=eval_time, expected_step_hours=8,
        )
        self.assertFalse(future_collection.trusted)
        self.assertEqual(future_collection.future_collections, 1)
        self.assertIn(oc.REASON_FUTURE_COLLECTION_TIMESTAMP, future_collection.reasons)

        off_record = _record(
            event_time=START + timedelta(hours=1),
            timestamp=START + timedelta(hours=1),
            collection_time=START + timedelta(hours=1, minutes=5),
        )
        off_grid = oc.evaluate_oi_series(
            [off_record], evaluation_time=START + timedelta(hours=2),
            expected_step_hours=8,
        )
        self.assertFalse(off_grid.trusted)
        self.assertTrue(off_grid.off_grid)
        self.assertEqual(len(off_grid.off_grid_records), 1)
        self.assertIn(oc.REASON_OFF_GRID, off_grid.reasons)
        self.assertEqual(off_grid.expected_events, oc.NOT_AVAILABLE)
        self.assertEqual(off_grid.coverage_pct, oc.NOT_AVAILABLE)
        self.assertEqual(off_grid.derived_state, oc.DERIVED_INCOMPLETE)

        gap_records = [
            _record(event_time=START, timestamp=START),
            _record(
                event_time=START + timedelta(hours=16),
                timestamp=START + timedelta(hours=16),
                collection_time=START + timedelta(hours=16, minutes=5),
            ),
        ]
        gap = oc.evaluate_oi_series(
            gap_records, evaluation_time=START + timedelta(hours=17),
            expected_step_hours=8,
        )
        self.assertFalse(gap.trusted)
        self.assertEqual(gap.derived_state, oc.DERIVED_INCOMPLETE)
        self.assertEqual(gap.unique_events, 2)
        self.assertEqual(gap.expected_events, 3)
        self.assertEqual(gap.missing_events, 1)
        self.assertEqual(gap.gap_count, 1)
        self.assertEqual(gap.gaps[0]["missing"], 1)
        self.assertEqual(gap.coverage_pct, 66.7)
        self.assertIn(oc.REASON_GAPS, gap.reasons)

        dup_records = [
            _record(event_time=START, timestamp=START),
            _record(
                event_time=START + timedelta(hours=8),
                timestamp=START + timedelta(hours=8),
                collection_time=START + timedelta(hours=8, minutes=5),
            ),
            _record(
                event_time=START + timedelta(hours=8),
                timestamp=START + timedelta(hours=8),
                collection_time=START + timedelta(hours=8, minutes=5),
            ),
        ]
        duplicate = oc.evaluate_oi_series(
            dup_records, evaluation_time=START + timedelta(hours=9),
            expected_step_hours=8,
        )
        self.assertFalse(duplicate.trusted)
        self.assertEqual(duplicate.duplicates, 1)
        self.assertEqual(duplicate.unique_events, 2)
        self.assertEqual(duplicate.expected_events, 2)
        self.assertEqual(duplicate.coverage_pct, 100.0)
        self.assertIn(oc.REASON_DUPLICATES, duplicate.reasons)
        self.assertEqual(duplicate.derived_state, oc.DERIVED_INCOMPLETE)

        empty = oc.evaluate_oi_series([], evaluation_time=eval_time)
        self.assertFalse(empty.trusted)
        self.assertEqual(empty.derived_state, oc.DERIVED_INCOMPLETE)
        self.assertIn(oc.REASON_EMPTY_SERIES, empty.reasons)
        self.assertIn(oc.REASON_ZERO_DENOMINATOR, empty.reasons)
        self.assertEqual(empty.expected_events, oc.NOT_AVAILABLE)
        self.assertEqual(empty.missing_events, oc.NOT_AVAILABLE)
        self.assertEqual(empty.coverage_pct, oc.NOT_AVAILABLE)

    def test_series_legacy_observations_mixed_scope_and_invalid_policies(self):
        eval_time = START + timedelta(hours=17)
        legacy = oc.OIRecord(
            pair="BTC/USDT:USDT", timestamp=START, event_time=None,
            collection_time=None, open_interest=Decimal("0"),
            open_interest_usd=None, mark_price=None, status=None,
            source_exchange=None, schema_ingestion_version=None,
        )
        legacy_result = oc.evaluate_oi_series([legacy], evaluation_time=eval_time)
        self.assertFalse(legacy_result.trusted)
        self.assertEqual(legacy_result.derived_state, oc.DERIVED_LEGACY_UNTRUSTED)
        self.assertEqual(legacy_result.legacy_records, 1)
        self.assertIn(oc.REASON_LEGACY_ROW, legacy_result.reasons)
        self.assertIn(oc.REASON_ZERO_DENOMINATOR, legacy_result.reasons)
        self.assertEqual(legacy_result.expected_events, oc.NOT_AVAILABLE)

        miss_result = oc.evaluate_oi_series(
            [_observation(status="MISSING")], evaluation_time=eval_time,
        )
        self.assertFalse(miss_result.trusted)
        self.assertEqual(miss_result.derived_state, oc.DERIVED_MISSING)
        self.assertIn(oc.REASON_STATUS_MISSING, miss_result.reasons)
        self.assertIn(oc.REASON_ZERO_DENOMINATOR, miss_result.reasons)
        err_result = oc.evaluate_oi_series(
            [_observation(status="ERROR")], evaluation_time=eval_time,
        )
        self.assertFalse(err_result.trusted)
        self.assertEqual(err_result.derived_state, oc.DERIVED_ERROR)
        self.assertIn(oc.REASON_STATUS_ERROR, err_result.reasons)

        mixed_records = [
            _record(pair="BTC/USDT:USDT", event_time=START, timestamp=START),
            _record(
                pair="ETH/USDT:USDT",
                event_time=START + timedelta(hours=8),
                timestamp=START + timedelta(hours=8),
                collection_time=START + timedelta(hours=8, minutes=5),
            ),
        ]
        mixed = oc.evaluate_oi_series(
            mixed_records, evaluation_time=START + timedelta(hours=9),
            expected_step_hours=8,
        )
        self.assertFalse(mixed.trusted)
        self.assertIn("MIXED_SERIES_SCOPE", mixed.reasons)
        self.assertEqual(mixed.expected_events, oc.NOT_AVAILABLE)
        self.assertEqual(mixed.derived_state, oc.DERIVED_INCOMPLETE)

        for bad_age in (0, -1, True, "2", float("nan"), float("inf")):
            bad = oc.evaluate_oi_series(
                [_record()], evaluation_time=START + timedelta(hours=2),
                max_age_hours=bad_age,
            )
            self.assertFalse(bad.trusted, bad_age)
            self.assertIn(oc.REASON_INVALID_MAX_AGE_HOURS, bad.reasons, bad_age)

        for bad_step in (0, -1, True, "8", float("nan"), float("inf"), 1e-9):
            bad = oc.evaluate_oi_series(
                [_record()], evaluation_time=START + timedelta(hours=2),
                expected_step_hours=bad_step,
            )
            self.assertFalse(bad.trusted, bad_step)
            self.assertIn(oc.REASON_INVALID_STEP_HOURS, bad.reasons, bad_step)
            self.assertEqual(bad.expected_events, oc.NOT_AVAILABLE)

        bad_eval = oc.evaluate_oi_series([_record()], evaluation_time=None)
        self.assertFalse(bad_eval.trusted)
        self.assertIn(oc.REASON_MISSING_EVALUATION_TIME, bad_eval.reasons)
        naive_eval = oc.evaluate_oi_series(
            [_record()], evaluation_time=datetime(2026, 1, 2, 1, 0),
        )
        self.assertFalse(naive_eval.trusted)
        self.assertIn(oc.REASON_INVALID_EVALUATION_TIME, naive_eval.reasons)

    def test_module_is_pure_without_django_orm_network_or_funding_interval(self):
        source = Path(oc.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_roots = set()
        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
                imported_modules.add(node.module)
        self.assertNotIn("django", imported_roots)
        self.assertNotIn("apps", imported_roots)
        forbidden_roots = {
            "requests", "urllib", "socket", "ccxt", "apscheduler",
            "scheduler_safety",
        }
        self.assertFalse(imported_roots & forbidden_roots)
        for forbidden in (
            "DerivativesMetric", "Candle", "funding_contract", "candle_contract",
        ):
            self.assertNotIn(forbidden, imported_modules)
        self.assertNotIn("interval_hours", source)
        self.assertNotIn("timezone.now", source)
        self.assertNotIn("datetime.now", source)
        self.assertNotIn("date.today", source)
        self.assertNotIn("time.time(", source)


if __name__ == "__main__":
    unittest.main()
