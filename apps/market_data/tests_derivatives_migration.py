"""F6-1 disposable SQLite migration proof for DerivativesMetric Package A.

Runs only against a new disposable SQLite database under the approved proof
root. Patches dotenv before Django setup. Covers fresh migration chain, upgrade
from 0012 with synthetic legacy rows (including zero-default rows), forward
schema/constraints/indexes, DB constraint probes, NULL-safe __str__, reverse/
rollback proof, backup/restore drill, and legacy preservation. No production/
restored/forensic DB, .env, network, scheduler, collector, writer, consumer or
runtime activation.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone as dt_timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
TABLE = "market_data_derivativesmetric"
TARGET_0013 = "0013_derivativesmetric_snapshot_contract_package_a"
BASE_0012 = "0012_openinteresthistory_contract_package_a"
SCHEMA_VERSION = "deriv-snapshot-contract-v1"

LEGACY_COLUMNS = (
    "id", "pair_id", "timestamp", "funding_rate", "predicted_funding_rate",
    "open_interest", "open_interest_usd", "mark_price", "spot_price",
    "next_funding_time",
)
NEW_COLUMNS = (
    "event_timestamp", "collection_timestamp", "source_exchange", "status",
    "funding_status", "oi_status", "mark_status", "spot_status",
    "schema_ingestion_version", "reason_code", "detail",
)
EXPECTED_CONSTRAINTS = (
    "chk_deriv_status", "chk_deriv_ts_mirror", "chk_deriv_collection",
    "chk_deriv_field_statuses", "chk_deriv_funding_val_status",
    "chk_deriv_oi_val_status", "chk_deriv_mark_val_status",
    "chk_deriv_spot_val_status", "chk_deriv_ok_provenance",
)
EXPECTED_INDEXES = (
    "idx_deriv_event_ts", "idx_deriv_status_scope", "idx_deriv_source_ver",
    "uniq_deriv_trusted_id",
)
INSERT_COLUMNS = (
    "pair_id", "timestamp", "funding_rate", "predicted_funding_rate",
    "open_interest", "open_interest_usd", "mark_price", "spot_price",
    "next_funding_time", "event_timestamp", "collection_timestamp",
    "source_exchange", "status", "funding_status", "oi_status",
    "mark_status", "spot_status", "schema_ingestion_version",
    "reason_code", "detail",
)


def sha256_file(path: Path):
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _close_connection():
    from django.db import connection
    if connection.connection is not None:
        connection.close()


def _hash_after_close(path: Path):
    _close_connection()
    return sha256_file(path)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _table_schema(cursor):
    cursor.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type = 'table' AND name = %s",
        [TABLE],
    )
    row = cursor.fetchone()
    table_sql = row[1] if row else ""
    cursor.execute(f"PRAGMA table_info({_q(TABLE)})")
    columns = {
        r[1]: {
            "type": r[2],
            "notnull": int(r[3]),
            "default": r[4],
            "pk": int(r[5]),
        }
        for r in cursor.fetchall()
    }
    cursor.execute(f"PRAGMA index_list({_q(TABLE)})")
    indexes = {}
    for idx in cursor.fetchall():
        idx_name = idx[1]
        cursor.execute(f"PRAGMA index_info({_q(idx_name)})")
        cols = [r[2] for r in cursor.fetchall()]
        indexes[idx_name] = {
            "unique": int(idx[2]),
            "origin": idx[3],
            "partial": int(idx[4]),
            "columns": cols,
        }
    constraints = sorted(
        name for name in EXPECTED_CONSTRAINTS
        if name in (table_sql or "")
    )
    return {
        "table_sql": table_sql or "",
        "columns": columns,
        "indexes": indexes,
        "constraints_present": constraints,
    }


def _schema_signature(schema):
    return {
        "columns": schema["columns"],
        "indexes": schema["indexes"],
        "constraints_present": schema["constraints_present"],
    }


def _assert_forward_schema(schema):
    for column in LEGACY_COLUMNS + NEW_COLUMNS:
        if column not in schema["columns"]:
            raise AssertionError(f"missing forward column: {column}")
    for column in NEW_COLUMNS:
        if schema["columns"][column]["notnull"] != 0:
            raise AssertionError(f"new column not nullable: {column}")
    for column in ("funding_rate", "open_interest"):
        info = schema["columns"][column]
        if info["notnull"] != 0:
            raise AssertionError(f"{column} must be nullable after forward: {info}")
        if info["default"] is not None:
            raise AssertionError(f"{column} must not keep default: {info}")
    if schema["columns"]["timestamp"]["notnull"] != 1:
        raise AssertionError("legacy timestamp must remain NOT NULL")
    for name in EXPECTED_CONSTRAINTS:
        if name not in schema["constraints_present"]:
            raise AssertionError(f"missing constraint: {name}")
    for name in EXPECTED_INDEXES:
        if name not in schema["indexes"]:
            raise AssertionError(f"missing index: {name}")
    uniq = schema["indexes"]["uniq_deriv_trusted_id"]
    if (uniq["unique"], uniq["partial"], uniq["columns"]) != (
        1, 1, ["pair_id", "event_timestamp"],
    ):
        raise AssertionError(f"bad trusted unique index: {uniq}")
    expected_index_columns = {
        "idx_deriv_event_ts": ["pair_id", "event_timestamp"],
        "idx_deriv_status_scope": ["pair_id", "status", "event_timestamp"],
        "idx_deriv_source_ver": [
            "source_exchange", "schema_ingestion_version",
            "collection_timestamp",
        ],
    }
    for idx_name, cols in expected_index_columns.items():
        info = schema["indexes"][idx_name]
        if info["unique"] != 0 or info["columns"] != cols:
            raise AssertionError(f"bad index {idx_name}: {info}")
    legacy_uniq = [
        info for info in schema["indexes"].values()
        if info["unique"] == 1 and info["columns"] == ["pair_id", "timestamp"]
    ]
    if not legacy_uniq:
        raise AssertionError("legacy unique_together (pair,timestamp) missing")
    legacy_index = [
        info for info in schema["indexes"].values()
        if info["columns"] == ["pair_id", "timestamp"] and info["unique"] == 0
    ]
    if not legacy_index:
        raise AssertionError("legacy (pair,-timestamp) index missing")
    return {
        "columns": True,
        "constraints": True,
        "indexes": True,
        "legacy_unique": True,
        "legacy_index": True,
        "funding_rate_nullable": True,
        "open_interest_nullable": True,
        "timestamp_not_null": True,
    }


def _assert_baseline_schema(schema):
    for column in LEGACY_COLUMNS:
        if column not in schema["columns"]:
            raise AssertionError(f"missing legacy column: {column}")
    for column in NEW_COLUMNS:
        if column in schema["columns"]:
            raise AssertionError(f"reverse left new column: {column}")
    for column in ("funding_rate", "open_interest"):
        if schema["columns"][column]["notnull"] != 1:
            raise AssertionError(f"reverse did not restore {column} NOT NULL")
    for name in EXPECTED_CONSTRAINTS:
        if name in schema["constraints_present"]:
            raise AssertionError(f"reverse left constraint: {name}")
    for name in EXPECTED_INDEXES:
        if name in schema["indexes"]:
            raise AssertionError(f"reverse left index: {name}")
    return {
        "legacy_columns": True,
        "new_columns_absent": True,
        "funding_rate_not_null": True,
        "open_interest_not_null": True,
        "new_constraints_absent": True,
        "new_indexes_absent": True,
        "legacy_unique_present": any(
            info["unique"] == 1 and info["columns"] == ["pair_id", "timestamp"]
            for info in schema["indexes"].values()
        ),
        "legacy_index_present": any(
            info["unique"] == 0 and info["columns"] == ["pair_id", "timestamp"]
            for info in schema["indexes"].values()
        ),
    }


def _make_synthetic_pair():
    from apps.exchanges.models import ExchangeAccount, TradingPair
    account = ExchangeAccount.objects.create(
        name="F6-1 Synthetic Disposable",
        exchange_id="bybit",
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    pair = TradingPair.objects.create(
        exchange=account,
        symbol="F6DERIV/USDT:USDT",
        base_asset="F6DERIV",
        quote_asset="USDT",
    )
    return pair


def _insert_legacy_rows(cursor, pair_id):
    rows = [
        (
            "2026-01-02 00:00:00", "0", "0", "0", "0.00", "0",
            "0", "2026-01-03 00:00:00",
        ),
        (
            "2026-01-02 01:00:00", "0.0001", None, "100.5000", "10000.00",
            "100.00000000", "99.50000000", None,
        ),
        (
            "2026-01-02 02:00:00", "-0.0002", "-0.0001", "0", None,
            None, None, None,
        ),
    ]
    for row in rows:
        timestamp, funding, predicted, oi, oi_usd, mark, spot, next_funding = row
        cursor.execute(
            f"INSERT INTO {_q(TABLE)} "
            "(pair_id, timestamp, funding_rate, predicted_funding_rate, "
            "open_interest, open_interest_usd, mark_price, spot_price, "
            "next_funding_time) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [pair_id, timestamp, funding, predicted, oi, oi_usd, mark, spot,
             next_funding],
        )


def _legacy_snapshot(cursor):
    cursor.execute(
        f"SELECT {', '.join(LEGACY_COLUMNS)} FROM {_q(TABLE)} ORDER BY id"
    )
    rows = [list(r) for r in cursor.fetchall()]
    return {
        "rows": rows,
        "count": len(rows),
        "ids": [r[0] for r in rows],
        "fingerprint": hashlib.sha256(
            json.dumps(rows, default=str, sort_keys=True).encode("utf-8")
        ).hexdigest().upper(),
    }


def _legacy_audit(cursor, snapshot, *, include_new=True):
    ids = snapshot["ids"]
    if not ids:
        raise AssertionError("legacy snapshot empty")
    placeholders = ",".join(["%s"] * len(ids))
    select_cols = ", ".join(LEGACY_COLUMNS)
    if include_new:
        select_cols += ", " + ", ".join(NEW_COLUMNS)
    cursor.execute(
        f"SELECT {select_cols} FROM {_q(TABLE)} "
        f"WHERE id IN ({placeholders}) ORDER BY id",
        ids,
    )
    rows = [list(r) for r in cursor.fetchall()]
    base_rows = [r[:len(LEGACY_COLUMNS)] for r in rows]
    if include_new:
        new_values = [r[len(LEGACY_COLUMNS):] for r in rows]
        all_new_null = all(
            all(value is None for value in values) for values in new_values
        )
    else:
        all_new_null = True
    return {
        "count": len(rows),
        "base_rows_equal_before": base_rows == snapshot["rows"],
        "all_new_fields_null": all_new_null,
        "new_fields_present": include_new,
        "legacy_fingerprint": hashlib.sha256(
            json.dumps(base_rows, default=str, sort_keys=True).encode("utf-8")
        ).hexdigest().upper(),
        "legacy_identity_values_preserved": (
            base_rows == snapshot["rows"] and all_new_null
        ),
        "legacy_untrusted": all_new_null,
        "ids": [r[0] for r in rows],
    }


def _attempt_probe(probes, label, expected_ok, sql, params):
    from django.db import IntegrityError, transaction
    ok = True
    error = None
    try:
        with transaction.atomic():
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
    except IntegrityError as exc:
        ok = False
        error = str(exc)
    actual = ok
    probes.append({
        "label": label,
        "expected_ok": expected_ok,
        "actual_ok": actual,
        "passed": actual == expected_ok,
        "error": error,
    })


def _full_row(pair_id, **overrides):
    values = {
        "pair_id": pair_id,
        "timestamp": "2026-01-03 00:00:00",
        "funding_rate": "0.0001",
        "predicted_funding_rate": "0.0002",
        "open_interest": "100.5000",
        "open_interest_usd": "10000.00",
        "mark_price": "100.00000000",
        "spot_price": "100.00000000",
        "next_funding_time": None,
        "event_timestamp": "2026-01-03 00:00:00",
        "collection_timestamp": "2026-01-03 00:05:00",
        "source_exchange": "bybit",
        "status": "OK",
        "funding_status": "OK",
        "oi_status": "OK",
        "mark_status": "OK",
        "spot_status": "OK",
        "schema_ingestion_version": SCHEMA_VERSION,
        "reason_code": None,
        "detail": None,
    }
    values.update(overrides)
    return [values[name] for name in INSERT_COLUMNS]


def _ts(day: int, hour: int, minute: int = 0, second: int = 0) -> str:
    return f"2026-01-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"


def _run_probes(cursor, pair_id, probes):
    from django.db import transaction
    prefix = (
        f"INSERT INTO {_q(TABLE)} "
        f"({', '.join(INSERT_COLUMNS)}) VALUES "
        f"({', '.join(['%s'] * len(INSERT_COLUMNS))})"
    )
    legacy_prefix = (
        f"INSERT INTO {_q(TABLE)} "
        "(pair_id, timestamp, funding_rate, open_interest) "
        "VALUES (%s, %s, %s, %s)"
    )

    def _case(label, expected, timestamp, **overrides):
        default_collection = f"{timestamp[:10]} {timestamp[11:13]}:05:00"
        return (
            label, expected, prefix,
            _full_row(
                pair_id,
                timestamp=timestamp,
                event_timestamp=overrides.pop("event_timestamp", timestamp),
                collection_timestamp=overrides.pop(
                    "collection_timestamp", default_collection,
                ),
                **overrides,
            ),
        )

    with transaction.atomic():
        cases = [
            _case("valid_ok_positive", True, _ts(3, 0)),
            _case(
                "valid_ok_explicit_zero", True, _ts(3, 1),
                funding_rate="0", predicted_funding_rate="0",
                open_interest="0", open_interest_usd="0.00",
                mark_price="0", spot_price="0",
            ),
            _case(
                "valid_spot_ok_not_applicable", True, _ts(3, 2),
                funding_rate=None, predicted_funding_rate=None,
                open_interest=None, open_interest_usd=None,
                mark_price="50000.00", spot_price="50000.00",
                funding_status="NOT_APPLICABLE",
                oi_status="NOT_APPLICABLE",
            ),
            _case(
                "valid_partial_error_isolation", True, _ts(3, 3),
                status="PARTIAL", funding_status="ERROR",
                funding_rate=None, predicted_funding_rate=None,
            ),
            _case(
                "valid_missing_observation", True, _ts(3, 4),
                event_timestamp=None,
                collection_timestamp=_ts(3, 4, 5),
                source_exchange=None, status="MISSING",
                funding_status="MISSING", oi_status="MISSING",
                mark_status="MISSING", spot_status="MISSING",
                funding_rate=None, predicted_funding_rate=None,
                open_interest=None, open_interest_usd=None,
                mark_price=None, spot_price=None,
                schema_ingestion_version=None,
                reason_code="NO_DATA", detail="synthetic missing",
            ),
            _case(
                "valid_error_observation", True, _ts(3, 5),
                event_timestamp=None,
                collection_timestamp=_ts(3, 5, 5),
                source_exchange=None, status="ERROR",
                funding_status="ERROR", oi_status="ERROR",
                mark_status="ERROR", spot_status="ERROR",
                funding_rate=None, predicted_funding_rate=None,
                open_interest=None, open_interest_usd=None,
                mark_price=None, spot_price=None,
                schema_ingestion_version=None,
                reason_code="READ_ERROR", detail="synthetic error",
            ),
            _case("reject_invalid_status", False, _ts(3, 6), status="BROKEN"),
            _case(
                "reject_mirror_mismatch", False, _ts(3, 7),
                event_timestamp=_ts(3, 8),
                collection_timestamp=_ts(3, 8, 5),
            ),
            _case(
                "reject_status_without_collection", False, _ts(3, 9),
                collection_timestamp=None,
            ),
            _case(
                "reject_field_status_null", False, _ts(3, 10),
                funding_status=None,
            ),
            _case(
                "reject_invalid_field_status", False, _ts(3, 11),
                funding_status="BROKEN",
            ),
            _case(
                "reject_funding_ok_null_rate", False, _ts(3, 12),
                funding_rate=None, predicted_funding_rate=None,
            ),
            _case(
                "reject_funding_not_applicable_with_rate", False, _ts(3, 13),
                funding_status="NOT_APPLICABLE", funding_rate="0",
                predicted_funding_rate=None,
            ),
            _case(
                "reject_funding_missing_with_predicted", False, _ts(3, 14),
                status="PARTIAL", funding_status="MISSING",
                funding_rate=None, predicted_funding_rate="0",
            ),
            _case(
                "reject_funding_missing_with_zero_rate", False, _ts(3, 15),
                status="PARTIAL", funding_status="MISSING",
                funding_rate="0", predicted_funding_rate=None,
            ),
            _case(
                "reject_oi_ok_null_open_interest", False, _ts(3, 16),
                open_interest=None, open_interest_usd=None,
            ),
            _case(
                "reject_oi_not_applicable_with_open_interest", False, _ts(3, 17),
                oi_status="NOT_APPLICABLE", open_interest="0",
                open_interest_usd=None,
            ),
            _case(
                "reject_oi_not_applicable_with_usd", False, _ts(3, 18),
                oi_status="NOT_APPLICABLE", open_interest=None,
                open_interest_usd="0",
            ),
            _case(
                "reject_oi_missing_with_zero", False, _ts(3, 19),
                status="PARTIAL", oi_status="MISSING",
                open_interest="0", open_interest_usd=None,
            ),
            _case(
                "reject_mark_ok_null", False, _ts(3, 20),
                mark_price=None,
            ),
            _case(
                "reject_mark_error_with_value", False, _ts(3, 21),
                status="PARTIAL", mark_status="ERROR", mark_price="0",
            ),
            _case(
                "reject_spot_ok_null", False, _ts(3, 22),
                spot_price=None,
            ),
            _case(
                "reject_spot_not_applicable_with_value", False, _ts(3, 23),
                spot_status="NOT_APPLICABLE", spot_price="0",
            ),
            _case(
                "reject_ok_missing_event", False, _ts(4, 0),
                event_timestamp=None, collection_timestamp=_ts(4, 0, 5),
            ),
            _case(
                "reject_ok_missing_source", False, _ts(4, 1),
                source_exchange=None,
            ),
            _case(
                "reject_ok_missing_version", False, _ts(4, 2),
                schema_ingestion_version=None,
            ),
            _case(
                "reject_duplicate_trusted_identity", False, _ts(3, 0),
                funding_rate="0.0099", open_interest="999",
            ),
            (
                "reject_legacy_duplicate_pair_timestamp", False,
                legacy_prefix,
                [pair_id, _ts(2, 0), "1", "1"],
            ),
        ]
        for label, expected, sql, params in cases:
            _attempt_probe(probes, label, expected, sql, params)
        transaction.set_rollback(True)
    return probes


def _null_safe_str_check(pair):
    from django.db import transaction
    from apps.market_data.models import DerivativesMetric
    timestamp = datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc)
    unsaved = DerivativesMetric(
        pair=pair,
        timestamp=timestamp,
        funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
    )
    unsaved_text = str(unsaved)
    if "FR=—" not in unsaved_text or "OI=—" not in unsaved_text:
        raise AssertionError(f"unsaved null-safe str failed: {unsaved_text}")

    legacy_zero = DerivativesMetric.objects.get(
        pair=pair, timestamp=datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
    )
    legacy_zero_text = str(legacy_zero)
    if "FR=0.0000%" not in legacy_zero_text or "OI=$0" not in legacy_zero_text:
        raise AssertionError(f"legacy zero str unexpected: {legacy_zero_text}")

    legacy_no_usd = DerivativesMetric.objects.get(
        pair=pair, timestamp=datetime(2026, 1, 2, 2, 0, tzinfo=dt_timezone.utc),
    )
    legacy_no_usd_text = str(legacy_no_usd)
    if "OI=—" not in legacy_no_usd_text:
        raise AssertionError(f"legacy null usd str unexpected: {legacy_no_usd_text}")

    before = DerivativesMetric.objects.count()
    with transaction.atomic():
        missing = DerivativesMetric.objects.create(
            pair=pair,
            timestamp=datetime(2026, 1, 5, 1, 0, tzinfo=dt_timezone.utc),
            event_timestamp=None,
            collection_timestamp=datetime(
                2026, 1, 5, 1, 5, tzinfo=dt_timezone.utc,
            ),
            funding_rate=None,
            predicted_funding_rate=None,
            open_interest=None,
            open_interest_usd=None,
            mark_price=None,
            spot_price=None,
            status="MISSING",
            funding_status="MISSING",
            oi_status="MISSING",
            mark_status="MISSING",
            spot_status="MISSING",
            reason_code="NO_DATA",
        )
        missing_text = str(missing)
        if "FR=—" not in missing_text or "OI=—" not in missing_text:
            raise AssertionError(f"persisted null-safe str failed: {missing_text}")
        transaction.set_rollback(True)
    after = DerivativesMetric.objects.count()
    if after != before:
        raise AssertionError(f"str rollback left rows: {before} -> {after}")
    return {
        "unsaved_null_text": unsaved_text,
        "legacy_zero_text": legacy_zero_text,
        "legacy_no_usd_text": legacy_no_usd_text,
        "persisted_missing_text": missing_text,
        "all_null_safe": True,
        "rollback_preserved_counts": True,
    }


def _write_evidence(path, payload):
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )


def _setup_environment(db_path: Path):
    absolute = db_path.resolve()
    if PROOF_ROOT.resolve() not in absolute.parents:
        raise RuntimeError(f"disposable DB outside proof root: {absolute}")
    if "db.sqlite3" in absolute.name.lower():
        raise RuntimeError(f"refusing default db path: {absolute}")
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    os.environ["DB_ENGINE"] = "sqlite"
    os.environ["DATABASE_PATH"] = str(absolute)
    os.environ.setdefault("DEBUG", "True")
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
    import django
    django.setup()
    from django.conf import settings
    configured = Path(settings.DATABASES["default"]["NAME"]).resolve()
    if configured != absolute:
        raise RuntimeError(f"Django DB mismatch: {configured} != {absolute}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="F6-1 disposable SQLite DerivativesMetric migration proof.",
    )
    parser.add_argument("--run-id", default="")
    args = parser.parse_args(argv)
    run_id = args.run_id or (
        "20261229-f6-1-deriv-migration-" + uuid.uuid4().hex[:8]
    )
    if any(sep in run_id for sep in ("/", "\\", "..")):
        raise SystemExit("invalid run-id")
    run_dir = PROOF_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    db_path = (run_dir / "deriv_f6_1.sqlite3").resolve()
    backup_path = (run_dir / "deriv_backup_0012.sqlite3").resolve()
    evidence_path = (run_dir / "deriv_migration_evidence.json").resolve()

    _setup_environment(db_path)
    from django.core.management import call_command
    from django.db import connection

    db_path.touch()
    fresh_before = _hash_after_close(db_path)
    call_command(
        "migrate", "market_data", TARGET_0013,
        verbosity=0, interactive=False,
    )
    fresh_forward_hash = _hash_after_close(db_path)
    with connection.cursor() as cursor:
        fresh_schema = _table_schema(cursor)
    fresh_checks = _assert_forward_schema(fresh_schema)

    call_command(
        "migrate", "market_data", BASE_0012,
        verbosity=0, interactive=False,
    )
    fresh_reverse_hash = _hash_after_close(db_path)
    with connection.cursor() as cursor:
        reverse_schema = _table_schema(cursor)
    reverse_checks = _assert_baseline_schema(reverse_schema)

    pair = _make_synthetic_pair()
    with connection.cursor() as cursor:
        _insert_legacy_rows(cursor, pair.id)
        legacy_before = _legacy_snapshot(cursor)
        baseline_schema = _table_schema(cursor)
    baseline_signature = _schema_signature(baseline_schema)
    pre_migration_hash = _hash_after_close(db_path)
    shutil.copyfile(db_path, backup_path)
    backup_hash = sha256_file(backup_path)
    if backup_hash != pre_migration_hash:
        raise AssertionError("backup hash differs from pre-migration DB")

    call_command(
        "migrate", "market_data", TARGET_0013,
        verbosity=0, interactive=False,
    )
    post_migration_hash = _hash_after_close(db_path)
    with connection.cursor() as cursor:
        forward_schema = _table_schema(cursor)
    forward_checks = _assert_forward_schema(forward_schema)
    if _schema_signature(forward_schema) != _schema_signature(fresh_schema):
        raise AssertionError("upgrade forward schema differs from fresh schema")
    with connection.cursor() as cursor:
        legacy_audit_forward = _legacy_audit(cursor, legacy_before)
        probes = _run_probes(cursor, pair.id, [])
        cursor.execute(f"SELECT COUNT(*) FROM {_q(TABLE)}")
        after_probe_count = cursor.fetchone()[0]
        legacy_audit_after_probes = _legacy_audit(cursor, legacy_before)
    if not legacy_audit_forward["legacy_identity_values_preserved"]:
        raise AssertionError(f"legacy changed after forward: {legacy_audit_forward}")
    if not all(p["passed"] for p in probes):
        raise AssertionError(
            "probe failures: " + json.dumps(
                [p for p in probes if not p["passed"]],
                ensure_ascii=False,
            )
        )
    if after_probe_count != legacy_before["count"]:
        raise AssertionError("probe transaction rollback left rows behind")
    if not legacy_audit_after_probes["legacy_identity_values_preserved"]:
        raise AssertionError("legacy changed after probe rollback")

    str_checks = _null_safe_str_check(pair)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {_q(TABLE)}")
        after_str_count = cursor.fetchone()[0]
    if after_str_count != legacy_before["count"]:
        raise AssertionError("NULL-safe str check left rows behind")

    call_command(
        "migrate", "market_data", BASE_0012,
        verbosity=0, interactive=False,
    )
    reverse_hash = _hash_after_close(db_path)
    with connection.cursor() as cursor:
        after_reverse_schema = _table_schema(cursor)
    after_reverse_checks = _assert_baseline_schema(after_reverse_schema)
    if _schema_signature(after_reverse_schema) != baseline_signature:
        raise AssertionError("reverse schema does not match baseline 0012")
    with connection.cursor() as cursor:
        legacy_audit_reverse = _legacy_audit(
            cursor, legacy_before, include_new=False,
        )
    if not legacy_audit_reverse["legacy_identity_values_preserved"]:
        raise AssertionError(f"legacy changed after reverse: {legacy_audit_reverse}")

    _close_connection()
    shutil.copyfile(backup_path, db_path)
    restored_hash = sha256_file(db_path)
    with connection.cursor() as cursor:
        restored_schema = _table_schema(cursor)
    restored_checks = _assert_baseline_schema(restored_schema)
    if _schema_signature(restored_schema) != baseline_signature:
        raise AssertionError("restored schema does not match baseline 0012")
    with connection.cursor() as cursor:
        legacy_audit_restored = _legacy_audit(
            cursor, legacy_before, include_new=False,
        )
    if not legacy_audit_restored["legacy_identity_values_preserved"]:
        raise AssertionError(f"legacy changed after restore: {legacy_audit_restored}")

    call_command(
        "migrate", "market_data", TARGET_0013,
        verbosity=0, interactive=False,
    )
    restored_forward_hash = _hash_after_close(db_path)
    with connection.cursor() as cursor:
        restored_forward_schema = _table_schema(cursor)
        restored_forward_checks = _assert_forward_schema(restored_forward_schema)
        legacy_audit_restored_forward = _legacy_audit(cursor, legacy_before)
    if not legacy_audit_restored_forward["legacy_identity_values_preserved"]:
        raise AssertionError("legacy changed after restored forward migration")
    if sha256_file(backup_path) != backup_hash:
        raise AssertionError("backup artifact was modified during drill")

    evidence = {
        "mode": "f6-1-derivativesmetric-migration-proof",
        "run_id": run_id,
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        "backup_artifact_unchanged": True,
        "hash_change_evidence": {
            "fresh_before": fresh_before,
            "fresh_forward_hash": fresh_forward_hash,
            "fresh_reverse_hash": fresh_reverse_hash,
            "pre_migration_hash_0012": pre_migration_hash,
            "backup_hash": backup_hash,
            "post_migration_hash_0013": post_migration_hash,
            "reverse_hash_0012": reverse_hash,
            "restore_hash_0012": restored_hash,
            "restored_forward_hash_0013": restored_forward_hash,
            "hash_equality_expected": False,
        },
        "fresh_forward_schema_checks": fresh_checks,
        "fresh_reverse_schema_checks": reverse_checks,
        "upgrade_forward_schema_checks": forward_checks,
        "upgrade_legacy_audit": legacy_audit_forward,
        "legacy_audit_after_probe_rollback": legacy_audit_after_probes,
        "null_safe_str_checks": str_checks,
        "probes_count": len(probes),
        "probes_passed": sum(1 for p in probes if p["passed"]),
        "probes": probes,
        "reverse_schema_checks": after_reverse_checks,
        "reverse_schema_matches_baseline_0012": True,
        "reverse_legacy_audit": legacy_audit_reverse,
        "restore_schema_checks": restored_checks,
        "restore_schema_matches_baseline_0012": True,
        "restore_legacy_audit": legacy_audit_restored,
        "restored_forward_schema_checks": restored_forward_checks,
        "restored_forward_legacy_audit": legacy_audit_restored_forward,
        "reverse_limitation": (
            "Reverse migration restores legacy NOT NULL funding_rate and "
            "open_interest columns and preserves legacy rows with non-null "
            "values; any surviving non-legacy snapshot row with NULL "
            "funding_rate or open_interest requires operator-approved backup/"
            "restore or forward strategy before rollback; no automatic repair/"
            "backfill or deletion was performed."
        ),
        "non_claims": {
            "production_or_restored_forensic_db": False,
            "postgresql_p3_05d": "NOT_RUN",
            "runtime": "STOP",
            "writer_or_consumer_changes": False,
            "network_scheduler_collector_paper_live_git": False,
            "settled_funding_claimed": False,
            "continuous_oi_history_claimed": False,
            "current_snapshot_only": True,
        },
    }
    _write_evidence(evidence_path, evidence)
    print(json.dumps({
        "status": "OK",
        "run_id": run_id,
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        "evidence_path": str(evidence_path),
        "evidence_sha256": sha256_file(evidence_path),
        "probes_passed": evidence["probes_passed"],
        "probes_count": evidence["probes_count"],
        "fresh_forward_ok": True,
        "fresh_reverse_ok": True,
        "upgrade_forward_ok": True,
        "reverse_ok": True,
        "backup_restore_ok": True,
        "legacy_preserved": True,
        "null_safe_str_ok": True,
        "hashes": evidence["hash_change_evidence"],
    }, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
