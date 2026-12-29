"""F4-1 disposable SQLite migration proof for FundingHistory contract package A.

Runs only against a new disposable SQLite database under the approved proof
root. Patches dotenv before Django setup. Covers fresh migration chain,
upgrade from 0010 with legacy rows, forward schema/constraints/indexes,
constraint probes, reverse/rollback proof, backup/restore drill, and legacy
identity/value/untrusted preservation. No production/restored/forensic DB,
network, scheduler, collector, writer, consumer or runtime activation.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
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
TABLE = "market_data_fundinghistory"
TARGET_0011 = "0011_fundinghistory_contract_package_a"
BASE_0010 = "0010_candle_contract_package_a"

LEGACY_COLUMNS = (
    "id", "pair_id", "timestamp", "rate", "interval_hours", "source",
)
NEW_COLUMNS = (
    "event_timestamp", "collection_timestamp", "source_exchange", "status",
    "schema_ingestion_version", "reason_code", "detail",
)
EXPECTED_CONSTRAINTS = (
    "chk_funding_status", "chk_funding_ts_mirror",
    "chk_funding_rate_status", "chk_funding_collection",
    "chk_funding_interval", "chk_funding_ok_provenance",
)
EXPECTED_INDEXES = (
    "idx_funding_event_ts", "idx_funding_status_scope",
    "idx_funding_source_ver", "uniq_funding_trusted_id",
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
    if schema["columns"]["rate"]["notnull"] != 0:
        raise AssertionError("rate must be nullable after forward migration")
    for name in EXPECTED_CONSTRAINTS:
        if name not in schema["constraints_present"]:
            raise AssertionError(f"missing constraint: {name}")
    for name in EXPECTED_INDEXES:
        if name not in schema["indexes"]:
            raise AssertionError(f"missing index: {name}")
    uniq = schema["indexes"][
        "uniq_funding_trusted_id"
    ]
    if (uniq["unique"], uniq["partial"], uniq["columns"]) != (
        1, 1, ["pair_id", "event_timestamp"],
    ):
        raise AssertionError(f"bad trusted unique index: {uniq}")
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
    checks = {
        "columns": True,
        "constraints": True,
        "indexes": True,
        "legacy_unique": True,
        "legacy_index": True,
        "rate_nullable": True,
    }
    return checks


def _assert_baseline_schema(schema):
    for column in LEGACY_COLUMNS:
        if column not in schema["columns"]:
            raise AssertionError(f"missing legacy column: {column}")
    for column in NEW_COLUMNS:
        if column in schema["columns"]:
            raise AssertionError(f"reverse left new column: {column}")
    if schema["columns"]["rate"]["notnull"] != 1:
        raise AssertionError("reverse did not restore rate NOT NULL")
    for name in EXPECTED_CONSTRAINTS:
        if name in schema["constraints_present"]:
            raise AssertionError(f"reverse left constraint: {name}")
    for name in EXPECTED_INDEXES:
        if name in schema["indexes"]:
            raise AssertionError(f"reverse left index: {name}")
    return {
        "legacy_columns": True,
        "new_columns_absent": True,
        "rate_not_null": True,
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
        name="F4-1 Synthetic Disposable",
        exchange_id="bybit",
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    pair = TradingPair.objects.create(
        exchange=account,
        symbol="F4FUND/USDT:USDT",
        base_asset="F4FUND",
        quote_asset="USDT",
    )
    return pair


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


def _insert_legacy_rows(cursor, pair_id):
    rows = [
        ("2026-01-02 00:00:00", "0.0001000000", 8, "bybit"),
        ("2026-01-02 12:00:00", "0", 12, "bybit"),
        ("2026-01-03 00:00:00", "-0.0002000000", 24, "binance_vision"),
    ]
    for ts, rate, interval_hours, source in rows:
        cursor.execute(
            f"INSERT INTO {_q(TABLE)} "
            "(pair_id, timestamp, rate, interval_hours, source) "
            "VALUES (%s, %s, %s, %s, %s)",
            [pair_id, ts, rate, interval_hours, source],
        )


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


def _run_probes(cursor, pair_id, probes):
    from django.db import transaction
    insert_prefix = (
        f"INSERT INTO {_q(TABLE)} "
        "(pair_id, timestamp, rate, interval_hours, source, "
        "event_timestamp, collection_timestamp, source_exchange, status, "
        "schema_ingestion_version, reason_code, detail) VALUES "
    )
    with transaction.atomic():
        valid_rows = [
            (
                "valid_ok_interval12_trusted",
                True,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 12:00:00", "0.0001000000", 12,
                    "bybit", "2026-01-04 12:00:00",
                    "2026-01-04 12:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "valid_ok_explicit_zero",
                True,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 08:00:00", "0", 8,
                    "bybit", "2026-01-04 08:00:00",
                    "2026-01-04 08:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "valid_missing_null_rate",
                True,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 16:00:00", None, 8,
                    "bybit", None, "2026-01-04 16:05:00", None,
                    "MISSING", None, "NO_DATA", "synthetic missing",
                ],
            ),
            (
                "valid_error_null_rate",
                True,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 20:00:00", None, 8,
                    "bybit", None, "2026-01-04 20:05:00", None,
                    "ERROR", None, "READ_ERROR", "synthetic error",
                ],
            ),
            (
                "reject_ok_null_rate",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 21:00:00", None, 8,
                    "bybit", "2026-01-04 21:00:00",
                    "2026-01-04 21:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_missing_nonnull_rate",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 22:00:00", "0", 8,
                    "bybit", None, "2026-01-04 22:05:00", None,
                    "MISSING", None, "NO_DATA", None,
                ],
            ),
            (
                "reject_ok_missing_provenance",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 23:00:00", "0.0001", 8,
                    "bybit", "2026-01-04 23:00:00",
                    "2026-01-04 23:05:00", None, "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_mirror_mismatch",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-05 00:00:00", "0.0001", 8,
                    "bybit", "2026-01-05 01:00:00",
                    "2026-01-05 01:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_invalid_status",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-05 02:00:00", "0.0001", 8,
                    "bybit", None, "2026-01-05 02:05:00", None,
                    "BROKEN", None, None, None,
                ],
            ),
            (
                "reject_interval_25_trusted",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-05 04:00:00", "0.0001", 25,
                    "bybit", "2026-01-05 04:00:00",
                    "2026-01-05 04:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_interval_0_trusted",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-05 05:00:00", "0.0001", 0,
                    "bybit", "2026-01-05 05:00:00",
                    "2026-01-05 05:05:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_nonnull_status_without_collection",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-05 06:00:00", None, 8,
                    "bybit", None, None, None,
                    "MISSING", None, "NO_DATA", None,
                ],
            ),
            (
                "reject_duplicate_trusted_identity",
                False,
                insert_prefix + "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    pair_id, "2026-01-04 12:00:00", "0.0002", 12,
                    "bybit", "2026-01-04 12:00:00",
                    "2026-01-04 12:06:00", "bybit", "OK",
                    "funding-contract-v1", None, None,
                ],
            ),
            (
                "reject_legacy_duplicate_pair_timestamp",
                False,
                f"INSERT INTO {_q(TABLE)} "
                "(pair_id, timestamp, rate, interval_hours, source) "
                "VALUES (%s, %s, %s, %s, %s)",
                [pair_id, "2026-01-02 00:00:00", "0.5", 8, "bybit"],
            ),
        ]
        for label, expected, sql, params in valid_rows:
            _attempt_probe(probes, label, expected, sql, params)
        transaction.set_rollback(True)
    return probes


def _capture_db_hash(db_path):
    _close_connection()
    return sha256_file(db_path)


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
        description="F4-1 disposable SQLite FundingHistory migration proof.",
    )
    parser.add_argument("--run-id", default="")
    args = parser.parse_args(argv)
    run_id = args.run_id or (
        "20261228-f4-1-migration-" + uuid.uuid4().hex[:8]
    )
    if any(sep in run_id for sep in ("/", "\\", "..")):
        raise SystemExit("invalid run-id")
    run_dir = PROOF_ROOT / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    db_path = (run_dir / "funding_f4_1.sqlite3").resolve()
    backup_path = (run_dir / "funding_backup_0010.sqlite3").resolve()
    evidence_path = (run_dir / "funding_migration_evidence.json").resolve()

    _setup_environment(db_path)
    from django.core.management import call_command
    from django.db import connection, transaction
    from django.db import IntegrityError  # noqa: F401
    from apps.exchanges.models import TradingPair

    db_path.touch()
    fresh_before = _capture_db_hash(db_path)
    call_command(
        "migrate", "market_data", TARGET_0011,
        verbosity=0, interactive=False,
    )
    fresh_forward_hash = _capture_db_hash(db_path)
    with connection.cursor() as cursor:
        fresh_schema = _table_schema(cursor)
    fresh_checks = _assert_forward_schema(fresh_schema)

    call_command(
        "migrate", "market_data", BASE_0010,
        verbosity=0, interactive=False,
    )
    fresh_reverse_hash = _capture_db_hash(db_path)
    with connection.cursor() as cursor:
        reverse_schema = _table_schema(cursor)
    reverse_checks = _assert_baseline_schema(reverse_schema)

    pair = _make_synthetic_pair()
    with connection.cursor() as cursor:
        _insert_legacy_rows(cursor, pair.id)
        legacy_before = _legacy_snapshot(cursor)
        baseline_schema = _table_schema(cursor)
    baseline_signature = _schema_signature(baseline_schema)
    pre_migration_hash = _capture_db_hash(db_path)
    shutil.copyfile(db_path, backup_path)
    backup_hash = sha256_file(backup_path)
    if backup_hash != pre_migration_hash:
        raise AssertionError("backup hash differs from pre-migration DB")

    call_command(
        "migrate", "market_data", TARGET_0011,
        verbosity=0, interactive=False,
    )
    post_migration_hash = _capture_db_hash(db_path)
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

    call_command(
        "migrate", "market_data", BASE_0010,
        verbosity=0, interactive=False,
    )
    reverse_hash = _capture_db_hash(db_path)
    with connection.cursor() as cursor:
        after_reverse_schema = _table_schema(cursor)
    after_reverse_checks = _assert_baseline_schema(after_reverse_schema)
    if _schema_signature(after_reverse_schema) != baseline_signature:
        raise AssertionError("reverse schema does not match baseline 0010")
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
        raise AssertionError("restored schema does not match baseline 0010")
    with connection.cursor() as cursor:
        legacy_audit_restored = _legacy_audit(
            cursor, legacy_before, include_new=False,
        )
    if not legacy_audit_restored["legacy_identity_values_preserved"]:
        raise AssertionError(f"legacy changed after restore: {legacy_audit_restored}")

    call_command(
        "migrate", "market_data", TARGET_0011,
        verbosity=0, interactive=False,
    )
    restored_forward_hash = _capture_db_hash(db_path)
    with connection.cursor() as cursor:
        restored_forward_schema = _table_schema(cursor)
        restored_forward_checks = _assert_forward_schema(restored_forward_schema)
        legacy_audit_restored_forward = _legacy_audit(cursor, legacy_before)
    if not legacy_audit_restored_forward["legacy_identity_values_preserved"]:
        raise AssertionError("legacy changed after restored forward migration")
    if sha256_file(backup_path) != backup_hash:
        raise AssertionError("backup artifact was modified during drill")

    evidence = {
        "mode": "f4-1-fundinghistory-migration-proof",
        "run_id": run_id,
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        "backup_artifact_unchanged": True,
        "hash_change_evidence": {
            "fresh_before": fresh_before,
            "fresh_forward_hash": fresh_forward_hash,
            "fresh_reverse_hash": fresh_reverse_hash,
            "pre_migration_hash_0010": pre_migration_hash,
            "backup_hash": backup_hash,
            "post_migration_hash_0011": post_migration_hash,
            "reverse_hash_0010": reverse_hash,
            "restore_hash_0010": restored_hash,
            "restored_forward_hash_0011": restored_forward_hash,
            "hash_equality_expected": False,
        },
        "fresh_forward_schema_checks": fresh_checks,
        "fresh_reverse_schema_checks": reverse_checks,
        "upgrade_forward_schema_checks": forward_checks,
        "upgrade_legacy_audit": legacy_audit_forward,
        "legacy_audit_after_probe_rollback": legacy_audit_after_probes,
        "probes_count": len(probes),
        "probes_passed": sum(1 for p in probes if p["passed"]),
        "probes": probes,
        "reverse_schema_checks": after_reverse_checks,
        "reverse_schema_matches_baseline_0010": True,
        "reverse_legacy_audit": legacy_audit_reverse,
        "restore_schema_checks": restored_checks,
        "restore_schema_matches_baseline_0010": True,
        "restore_legacy_audit": legacy_audit_restored,
        "restored_forward_schema_checks": restored_forward_checks,
        "restored_forward_legacy_audit": legacy_audit_restored_forward,
        "reverse_limitation": (
            "Reverse migration restores legacy columns/constraints and preserves "
            "rows whose rate is non-null (legacy rows); any surviving non-legacy "
            "NULL-rate row would require operator-approved backup/restore or "
            "forward strategy before rollback; no automatic repair/backfill."
        ),
        "non_claims": {
            "production_or_restored_forensic_db": False,
            "postgresql_p3_05d": "NOT_RUN",
            "runtime": "STOP",
            "writer_or_consumer_changes": False,
            "network_scheduler_collector_paper_live_git": False,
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
        "hashes": evidence["hash_change_evidence"],
    }, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
