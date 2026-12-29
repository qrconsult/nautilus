"""P3-05A disposable SQLite verification/proof script (no production/restored DB).

Run from the repository root, for example:
    PYTHONIOENCODING=utf-8 python apps/market_data/tests_candle_package_a_migration.py \
        --mode fresh --run-id <run-id>
    PYTHONIOENCODING=utf-8 python apps/market_data/tests_candle_package_a_migration.py \
        --mode upgrade --run-id <run-id>

The script:
- patches dotenv.load_dotenv to a no-op before Django settings load (does not
  read or modify .env);
- forces DB_ENGINE=sqlite and an absolute disposable DATABASE_PATH under
  C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof/<run-id>/;
- applies the approved migration chain on a synthetic disposable SQLite DB;
- records generated SQL, schema snapshots/diff, legacy identity/value audit,
  before/after DB hashes and focused constraint probes.

It intentionally does NOT implement full P3-05B reverse proof, P3-05C backup/
restore drill or P3-05D PostgreSQL proof; those remain separate STOP tasks.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
CANDLE_TABLE = "market_data_candle"
OBS_TABLE = "market_data_candleobservation"
EXPECTED_CANDLE_NEW_COLUMNS = {
    "event_timestamp": 0,
    "collection_timestamp": 0,
    "source_exchange": 0,
    "status": 0,
    "schema_ingestion_version": 0,
}
EXPECTED_OBS_COLUMNS = {
    "id": 1,
    "pair_id": 1,
    "timeframe": 1,
    "event_timestamp": 0,
    "collection_timestamp": 1,
    "source_exchange": 0,
    "status": 1,
    "schema_ingestion_version": 0,
    "reason_code": 0,
    "detail": 0,
}
EXPECTED_NEW_INDEXES = {
    "idx_candle_event_ts",
    "idx_candle_status_scope",
    "idx_candle_source_ver",
    "idx_candle_obs_scope",
    "idx_candle_obs_status",
    "idx_candle_obs_source",
}
EXPECTED_CONSTRAINTS = {
    "chk_candle_status",
    "chk_candle_ts_mirror",
    "uniq_candle_trusted_id",
    "chk_candle_obs_status",
    "chk_candle_obs_timeframe",
}


def sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump_json(path: Path, payload) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
        encoding="utf-8",
    )


def _hash_after_flush(db_path: Path) -> str | None:
    """Checkpoint WAL, close connection, then hash the on-disk DB file."""
    from django.db import connection

    if connection.connection is not None:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
        connection.close()
    return sha256_file(db_path)


def _schema_snapshot(cursor) -> dict:
    tables = [CANDLE_TABLE, OBS_TABLE]
    cursor.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE tbl_name IN (%s, %s) ORDER BY type, name",
        tuple(tables),
    )
    objects = [
        {"type": row[0], "name": row[1], "tbl_name": row[2], "sql": row[3]}
        for row in cursor.fetchall()
    ]
    table_info = {}
    for table in tables:
        cursor.execute(f"PRAGMA table_info({table})")
        table_info[table] = [
            {
                "cid": row[0],
                "name": row[1],
                "type": row[2],
                "notnull": row[3],
                "dflt_value": row[4],
                "pk": row[5],
            }
            for row in cursor.fetchall()
        ]
    indexes = {}
    for table in tables:
        cursor.execute(f"PRAGMA index_list({table})")
        table_indexes = []
        for row in cursor.fetchall():
            # seq, name, unique, origin, partial
            idx_name = row[1]
            cursor.execute(f"PRAGMA index_info({idx_name})")
            columns = [
                {"seqno": c[0], "cid": c[1], "name": c[2]}
                for c in cursor.fetchall()
            ]
            table_indexes.append(
                {
                    "name": idx_name,
                    "unique": row[2],
                    "origin": row[3],
                    "partial": row[4],
                    "columns": columns,
                }
            )
        indexes[table] = sorted(table_indexes, key=lambda item: item["name"])
    return {"objects": objects, "table_info": table_info, "indexes": indexes}


def _diff_schemas(before: dict, after: dict) -> dict:
    before_objects = {(o["type"], o["name"]) for o in before["objects"]}
    after_objects = {(o["type"], o["name"]) for o in after["objects"]}
    added_objects = sorted(after_objects - before_objects)
    removed_objects = sorted(before_objects - after_objects)
    changed_sql = []
    before_sql = {o["name"]: o["sql"] for o in before["objects"]}
    after_sql = {o["name"]: o["sql"] for o in after["objects"]}
    for name in sorted(set(before_sql) & set(after_sql)):
        if before_sql[name] != after_sql[name]:
            changed_sql.append(name)
    before_cols = before["table_info"].get(CANDLE_TABLE, [])
    after_cols = after["table_info"].get(CANDLE_TABLE, [])
    before_by_name = {c["name"]: c for c in before_cols}
    after_by_name = {c["name"]: c for c in after_cols}
    legacy_columns = sorted(set(before_by_name) & set(after_by_name))
    legacy_changed = [
        name for name in legacy_columns
        if before_by_name[name] != after_by_name[name]
    ]
    added_columns = sorted(set(after_by_name) - set(before_by_name))
    removed_columns = sorted(set(before_by_name) - set(after_by_name))
    before_idx = {
        (table, idx["name"]): idx
        for table, items in before["indexes"].items()
        for idx in items
    }
    after_idx = {
        (table, idx["name"]): idx
        for table, items in after["indexes"].items()
        for idx in items
    }
    return {
        "added_objects": added_objects,
        "removed_objects": removed_objects,
        "changed_table_or_index_sql_names": changed_sql,
        "legacy_candle_columns_checked": legacy_columns,
        "legacy_candle_columns_changed": legacy_changed,
        "candle_columns_added": added_columns,
        "candle_columns_removed": removed_columns,
        "indexes_added": sorted(
            f"{table}:{name}" for (table, name) in set(after_idx) - set(before_idx)
        ),
        "indexes_removed": sorted(
            f"{table}:{name}" for (table, name) in set(before_idx) - set(after_idx)
        ),
        "indexes_changed": sorted(
            f"{table}:{name}"
            for (table, name) in set(before_idx) & set(after_idx)
            if before_idx[(table, name)] != after_idx[(table, name)]
        ),
    }


def _expected_schema_checks(cursor) -> dict:
    checks = {}
    cursor.execute(f"PRAGMA table_info({CANDLE_TABLE})")
    candle_cols = {row[1]: row for row in cursor.fetchall()}
    checks["candle_new_columns_nullable"] = all(
        name in candle_cols and candle_cols[name][3] == 0
        for name in EXPECTED_CANDLE_NEW_COLUMNS
    )
    checks["candle_legacy_required_columns_present"] = all(
        name in candle_cols for name in
        ("pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume")
    )
    checks["candle_legacy_ohlcv_not_null"] = all(
        candle_cols[name][3] == 1
        for name in ("pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume")
    )
    cursor.execute(f"PRAGMA table_info({OBS_TABLE})")
    obs_cols = {row[1]: row for row in cursor.fetchall()}
    checks["observation_columns_exact"] = {
        name: (name in obs_cols and obs_cols[name][3] == notnull)
        for name, notnull in EXPECTED_OBS_COLUMNS.items()
    }
    checks["observation_no_ohlcv_columns"] = not any(
        name in obs_cols for name in ("open", "high", "low", "close", "volume")
    )
    cursor.execute(
        "SELECT name, sql FROM sqlite_master WHERE type IN ('index', 'table') "
        "AND tbl_name IN (%s, %s)",
        (CANDLE_TABLE, OBS_TABLE),
    )
    sql_by_name = {}
    sql_all = []
    for name, sql in cursor.fetchall():
        sql_all.append(sql or "")
        if name:
            sql_by_name[name] = sql or ""
    checks["new_indexes_present"] = sorted(
        name for name in EXPECTED_NEW_INDEXES if name in sql_by_name
    )
    checks["constraints_present_in_sql"] = sorted(
        name for name in EXPECTED_CONSTRAINTS if any(name in s for s in sql_all)
    )
    return checks


def _assert_schema_checks(checks: dict) -> None:
    """Fail the proof if any required schema assertion is false/missing."""
    required_true = (
        "candle_new_columns_nullable",
        "candle_legacy_required_columns_present",
        "candle_legacy_ohlcv_not_null",
        "observation_no_ohlcv_columns",
    )
    for key in required_true:
        if checks.get(key) is not True:
            raise AssertionError(f"schema check failed: {key}={checks.get(key)!r}")
    obs_exact = checks.get("observation_columns_exact")
    if not isinstance(obs_exact, dict):
        raise AssertionError("schema check missing observation_columns_exact")
    if set(obs_exact) != set(EXPECTED_OBS_COLUMNS):
        raise AssertionError(
            f"observation column set mismatch: {sorted(obs_exact)} != {sorted(EXPECTED_OBS_COLUMNS)}"
        )
    if not all(value is True for value in obs_exact.values()):
        raise AssertionError(f"observation column nullability check failed: {obs_exact}")
    new_indexes = set(checks.get("new_indexes_present") or [])
    if not EXPECTED_NEW_INDEXES.issubset(new_indexes):
        raise AssertionError(
            f"missing expected indexes: {sorted(EXPECTED_NEW_INDEXES - new_indexes)}"
        )
    constraints = set(checks.get("constraints_present_in_sql") or [])
    if not EXPECTED_CONSTRAINTS.issubset(constraints):
        raise AssertionError(
            f"missing expected constraints: {sorted(EXPECTED_CONSTRAINTS - constraints)}"
        )


def _assert_legacy_audit(audit: dict, legacy_before: dict) -> None:
    """Fail the proof unless legacy rows have exact identity/value preservation."""
    if audit.get("all_legacy_rows_unchanged") is not True:
        raise AssertionError(f"legacy identity/value audit failed: {audit}")
    if audit.get("all_new_fields_null_on_legacy") is not True:
        raise AssertionError(f"legacy new-fields-null audit failed: {audit}")
    if audit.get("count_after") != legacy_before.get("count"):
        raise AssertionError(
            f"legacy row count mismatch: {audit.get('count_after')} != {legacy_before.get('count')}"
        )
    before_ids = set(legacy_before.get("ids") or [])
    after_ids = {item.get("id") for item in audit.get("legacy_rows") or []}
    if after_ids != before_ids:
        raise AssertionError(
            f"legacy ID set mismatch: after={sorted(after_ids)} before={sorted(before_ids)}"
        )
    if len(audit.get("legacy_rows") or []) != legacy_before.get("count"):
        raise AssertionError(
            f"legacy audit row length mismatch: {len(audit.get('legacy_rows') or [])} != {legacy_before.get('count')}"
        )


def _assert_probes(probes: list[dict]) -> None:
    """Fail the proof unless every probe expected == actual."""
    for probe in probes:
        if probe.get("expected") != probe.get("actual"):
            raise AssertionError(f"probe mismatch: {probe}")


def _make_synthetic_pair():
    from apps.exchanges.models import ExchangeAccount, TradingPair

    account = ExchangeAccount.objects.create(
        name="P3-05A Synthetic Disposable",
        exchange_id="bybit",
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    pair = TradingPair.objects.create(
        exchange=account,
        symbol="AAA/USDT:USDT",
        base_asset="AAA",
        quote_asset="USDT",
    )
    return account, pair


def _insert_legacy_rows(cursor, pair_id: int):
    rows = [
        ("1h", "2026-01-02 08:00:00", "100", "110", "90", "105", "1000"),
        ("12h", "2026-01-02 09:00:00", "200", "220", "180", "210", "500"),
        ("1h", "2026-01-02 10:00:00", "0", "0", "0", "0", "0"),
    ]
    for timeframe, ts, o, h, l, c, v in rows:
        cursor.execute(
            f"INSERT INTO {CANDLE_TABLE} "
            "(pair_id, timeframe, timestamp, open, high, low, close, volume) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (pair_id, timeframe, ts, o, h, l, c, v),
        )


def _legacy_snapshot(cursor):
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume "
        f"FROM {CANDLE_TABLE} ORDER BY id"
    )
    ids = [row[0] for row in cursor.fetchall()]
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume "
        f"FROM {CANDLE_TABLE} ORDER BY id"
    )
    rows = [list(row) for row in cursor.fetchall()]
    return {"ids": ids, "rows": rows, "count": len(rows)}


def _legacy_audit(cursor, before_snapshot):
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume, "
        f"event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version "
        f"FROM {CANDLE_TABLE} WHERE id IN ({','.join('%s' for _ in before_snapshot['ids'])}) "
        f"ORDER BY id",
        tuple(before_snapshot["ids"]),
    )
    after_rows = [list(row) for row in cursor.fetchall()]
    legacy_fields = []
    new_fields_all_null = []
    before_by_id = {row[0]: row for row in before_snapshot["rows"]}
    for row in after_rows:
        legacy_fields.append({
            "id": row[0],
            "matches_before": before_by_id.get(row[0]) == row[:9],
            "legacy_values": row[:9],
            "new_fields": {
                "event_timestamp": row[9],
                "collection_timestamp": row[10],
                "source_exchange": row[11],
                "status": row[12],
                "schema_ingestion_version": row[13],
            },
        })
        new_fields_all_null.append(all(v is None for v in row[9:]))
    return {
        "legacy_rows": legacy_fields,
        "all_legacy_rows_unchanged": all(item["matches_before"] for item in legacy_fields),
        "all_new_fields_null_on_legacy": all(new_fields_all_null),
        "count_after": len(after_rows),
    }


def _attempt_insert(cursor, label, sql, params):
    from django.db import IntegrityError, transaction

    try:
        with transaction.atomic():
            cursor.execute(sql, tuple(params))
    except IntegrityError as exc:
        return {"label": label, "result": "REJECTED", "error": str(exc)}
    return {"label": label, "result": "ACCEPTED", "error": None}


def _insert_candle(cursor, **kw):
    cols = [
        "pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume",
        "event_timestamp", "collection_timestamp", "source_exchange", "status",
        "schema_ingestion_version",
    ]
    placeholders = ", ".join("%s" for _ in cols)
    cursor.execute(
        f"INSERT INTO {CANDLE_TABLE} ({', '.join(cols)}) VALUES ({placeholders})",
        tuple(kw.get(col) for col in cols),
    )


def _run_probes(cursor, pair, legacy_pair_id=None, legacy_timestamp=None, legacy_timeframe="1h"):
    from django.db import IntegrityError, transaction
    from apps.exchanges.models import TradingPair

    results = []

    def insert_probe(label, expect_accept, **values):
        try:
            with transaction.atomic():
                _insert_candle(cursor, **values)
            outcome = "ACCEPTED"
            err = None
        except IntegrityError as exc:
            outcome = "REJECTED"
            err = str(exc)
        results.append({"label": label, "expected": "ACCEPTED" if expect_accept else "REJECTED",
                        "actual": outcome, "error": err})
        if expect_accept and outcome != "ACCEPTED":
            raise AssertionError(f"{label} expected ACCEPTED, got {outcome}: {err}")
        if not expect_accept and outcome != "REJECTED":
            raise AssertionError(f"{label} expected REJECTED, got ACCEPTED")

    base_ts = "2026-01-02 11:00:00"
    base_event = "2026-01-02 11:00:00"
    base_collection = "2026-01-02 11:05:00"
    base_values = dict(
        pair_id=pair.id, timeframe="1h", timestamp=base_ts,
        open="100", high="110", low="90", close="105", volume="1000",
        event_timestamp=base_event, collection_timestamp=base_collection,
        source_exchange="bybit", status="OK",
        schema_ingestion_version="candle-contract-v1",
    )

    # 1. New trusted mirrored row accepted.
    insert_probe("new_trusted_mirror_insert", True, **base_values)

    # 2. Mirror mismatch rejected.
    mismatch = dict(base_values)
    mismatch.update(timestamp="2026-01-02 12:00:00", event_timestamp="2026-01-02 12:30:00")
    insert_probe("mirror_mismatch_rejected", False, **mismatch)

    # 3. Duplicate same event/source/version rejected by effective identity.
    insert_probe("duplicate_same_event_same_version_rejected", False,
                 **{**base_values, "collection_timestamp": "2026-01-02 11:06:00"})

    # 4. Same event with different schema_ingestion_version rejected.
    insert_probe("same_event_different_version_rejected", False,
                 **{**base_values, "schema_ingestion_version": "candle-contract-v2",
                    "collection_timestamp": "2026-01-02 11:07:00"})

    # 5. Same event with different source_exchange rejected (canonical identity).
    insert_probe("same_event_different_source_rejected", False,
                 **{**base_values, "source_exchange": "binance",
                    "collection_timestamp": "2026-01-02 11:08:00"})

    # 6. Same event different pair/timeframe allowed (different pair).
    second_pair = TradingPair.objects.create(
        exchange=pair.exchange, symbol="BBB/USDT:USDT",
        base_asset="BBB", quote_asset="USDT",
    )
    insert_probe("same_event_different_pair_accepted", True,
                 **{**base_values, "pair_id": second_pair.id})

    # 7. Different event same pair accepted.
    insert_probe("different_event_same_pair_accepted", True,
                 **{**base_values, "timestamp": "2026-01-02 12:00:00",
                    "event_timestamp": "2026-01-02 12:00:00",
                    "collection_timestamp": "2026-01-02 12:05:00"})

    # 8. Legacy timestamp collision rejected, legacy preserved.
    if legacy_timestamp is not None and legacy_pair_id is not None:
        insert_probe("new_row_collides_with_legacy_timestamp_rejected", False,
                     **{**base_values, "pair_id": legacy_pair_id,
                        "timeframe": legacy_timeframe,
                        "timestamp": legacy_timestamp,
                        "event_timestamp": legacy_timestamp,
                        "collection_timestamp": "2026-01-02 12:00:00"})

    # 9. Legacy-shaped duplicate key rejected by retained legacy unique_together.
    insert_probe("legacy_shaped_duplicate_timestamp_rejected", False,
                 **{k: base_values[k] for k in
                    ("pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume")},
                 **{k: None for k in
                    ("event_timestamp", "collection_timestamp", "source_exchange", "status", "schema_ingestion_version")})

    # 10. Candle.status only NULL/OK: MISSING/ERROR/NOT_APPLICABLE rejected.
    for bad_status in ("MISSING", "ERROR", "NOT_APPLICABLE", "UNKNOWN"):
        insert_probe(f"candle_status_{bad_status}_rejected", False,
                     **{**base_values, "timestamp": f"2026-01-02 13:0{len(results)}:00",
                        "event_timestamp": f"2026-01-02 13:0{len(results)}:00",
                        "collection_timestamp": "2026-01-02 13:10:00", "status": bad_status})

    # 11. New legacy-shaped row with NULL status accepted (legacy semantics).
    insert_probe("legacy_shaped_null_status_accepted", True,
                 pair_id=pair.id, timeframe="1h", timestamp="2026-01-02 14:00:00",
                 open="1", high="2", low="1", close="2", volume="3",
                 event_timestamp=None, collection_timestamp=None,
                 source_exchange=None, status=None, schema_ingestion_version=None)

    # 12. CandleObservation probes.
    obs_sql = (
        f"INSERT INTO {OBS_TABLE} "
        "(pair_id, timeframe, event_timestamp, collection_timestamp, source_exchange, "
        "status, schema_ingestion_version, reason_code, detail) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    obs_cases = [
        ("observation_missing_nullable_provenance_accepted", True,
         [pair.id, "1h", None, "2026-01-02 12:00:00", None, "MISSING", None, "NO_DATA", None]),
        ("observation_error_accepted", True,
         [pair.id, "1h", "2026-01-02 12:00:00", "2026-01-02 12:01:00", "bybit", "ERROR", "candle-contract-v1", "READ_TIMEOUT", "synthetic"]),
        ("observation_duplicate_allowed_no_unique", True,
         [pair.id, "1h", None, "2026-01-02 12:00:00", None, "MISSING", None, "NO_DATA", None]),
        ("observation_status_ok_rejected", False,
         [pair.id, "1h", None, "2026-01-02 12:02:00", None, "OK", None, "NO_DATA", None]),
        ("observation_12h_rejected", False,
         [pair.id, "12h", None, "2026-01-02 12:03:00", None, "MISSING", None, "NO_DATA", None]),
        ("observation_unsupported_timeframe_rejected", False,
         [pair.id, "2h", None, "2026-01-02 12:04:00", None, "MISSING", None, "NO_DATA", None]),
        ("observation_missing_timeframe_rejected", False,
         [pair.id, None, None, "2026-01-02 12:05:00", None, "MISSING", None, "NO_DATA", None]),
        ("observation_missing_collection_timestamp_rejected", False,
         [pair.id, "1h", None, None, None, "MISSING", None, "NO_DATA", None]),
    ]
    for label, expect_accept, params in obs_cases:
        result = _attempt_insert(cursor, label,
                                 f"INSERT INTO {OBS_TABLE} "
                                 "(pair_id, timeframe, event_timestamp, collection_timestamp, "
                                 "source_exchange, status, schema_ingestion_version, reason_code, detail) "
                                 "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", params)
        # _attempt_insert uses IntegrityError import; use same expected check
        results.append({"label": label, "expected": "ACCEPTED" if expect_accept else "REJECTED",
                        "actual": result["result"], "error": result["error"]})
        if expect_accept and result["result"] != "ACCEPTED":
            raise AssertionError(f"{label} expected ACCEPTED: {result}")
        if not expect_accept and result["result"] != "REJECTED":
            raise AssertionError(f"{label} expected REJECTED: {result}")

    # 13. CandleObservation has no OHLCV columns.
    cursor.execute(f"PRAGMA table_info({OBS_TABLE})")
    obs_col_names = {row[1] for row in cursor.fetchall()}
    no_ohlcv = not any(name in obs_col_names for name in ("open", "high", "low", "close", "volume"))
    results.append({"label": "observation_no_ohlcv_columns", "expected": "ACCEPTED",
                    "actual": "ACCEPTED" if no_ohlcv else "REJECTED", "error": None})
    if not no_ohlcv:
        raise AssertionError("CandleObservation unexpectedly has OHLCV columns")

    # 14. Pair deletion blocked by PROTECT FK when observation exists.
    protected = False
    protected_error = None
    try:
        with transaction.atomic():
            cursor.execute("DELETE FROM exchanges_tradingpair WHERE id = %s", (pair.id,))
    except IntegrityError as exc:
        protected = True
        protected_error = str(exc)
    results.append({"label": "pair_delete_blocked_by_protect", "expected": "REJECTED",
                    "actual": "REJECTED" if protected else "ACCEPTED", "error": protected_error})
    if not protected:
        raise AssertionError("DELETE pair unexpectedly succeeded with CandleObservation rows")

    return results


def _setup_environment(db_path: Path):
    absolute = db_path.resolve()
    proof_root_resolved = PROOF_ROOT.resolve()
    if proof_root_resolved not in absolute.parents:
        raise RuntimeError(f"disposable DB path outside approved proof root: {absolute}")
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    os.environ["DB_ENGINE"] = "sqlite"
    os.environ["DATABASE_PATH"] = str(absolute)
    os.environ.setdefault("DEBUG", "True")

    # Prevent config.settings from reading .env (hard boundary).
    import dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False
    import django
    django.setup()
    from django.conf import settings
    configured = Path(settings.DATABASES["default"]["NAME"]).resolve()
    if configured != absolute:
        raise RuntimeError(f"Django DATABASE_PATH mismatch: {configured} != {absolute}")
    if "db.sqlite3" in str(configured).lower():
        raise RuntimeError(f"refusing non-disposable DB path: {configured}")


def _run_fresh(run_dir: Path, db_path: Path):
    from django.core.management import call_command
    from django.db import connection

    db_path.touch()
    before_hash = sha256_file(db_path)
    call_command("migrate", "market_data", "0010_candle_contract_package_a", verbosity=0, interactive=False)
    after_migration_hash = _hash_after_flush(db_path)

    sql_buf = io.StringIO()
    with redirect_stdout(sql_buf):
        call_command("sqlmigrate", "market_data", "0010_candle_contract_package_a", verbosity=1)
    (run_dir / "fresh_sqlmigrate_0010.sql").write_text(sql_buf.getvalue(), encoding="utf-8")

    with connection.cursor() as cursor:
        schema = _schema_snapshot(cursor)
        dump_json(run_dir / "fresh_schema.json", schema)
        checks = _expected_schema_checks(cursor)
        _assert_schema_checks(checks)
        pair = _make_synthetic_pair()[1]
        probes = _run_probes(cursor, pair)
    _assert_probes(probes)
    final_hash = _hash_after_flush(db_path)
    evidence = {
        "mode": "fresh",
        "db_path": str(db_path),
        "before_hash": before_hash,
        "after_migration_hash": after_migration_hash,
        "final_hash_after_probes": final_hash,
        "hash_equality_expected": False,
        "schema_checks": checks,
        "probes": probes,
        "sqlmigrate_file": str(run_dir / "fresh_sqlmigrate_0010.sql"),
    }
    dump_json(run_dir / "fresh_evidence.json", evidence)
    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def _run_upgrade(run_dir: Path, db_path: Path):
    from django.core.management import call_command
    from django.db import connection

    call_command("migrate", "market_data", "0009_liquidity_hunter", verbosity=0, interactive=False)
    with connection.cursor() as cursor:
        pair = _make_synthetic_pair()[1]
        _insert_legacy_rows(cursor, pair.id)
        before_schema = _schema_snapshot(cursor)
        legacy_before = _legacy_snapshot(cursor)
    dump_json(run_dir / "upgrade_schema_before_0010.json", before_schema)
    dump_json(run_dir / "upgrade_legacy_before.json", legacy_before)
    before_hash = _hash_after_flush(db_path)

    call_command("migrate", "market_data", "0010_candle_contract_package_a", verbosity=0, interactive=False)
    after_hash = _hash_after_flush(db_path)

    with connection.cursor() as cursor:
        after_schema = _schema_snapshot(cursor)
        dump_json(run_dir / "upgrade_schema_after_0010.json", after_schema)
        diff = _diff_schemas(before_schema, after_schema)
        dump_json(run_dir / "upgrade_schema_diff.json", diff)
        checks = _expected_schema_checks(cursor)
        _assert_schema_checks(checks)
        audit = _legacy_audit(cursor, legacy_before)
        _assert_legacy_audit(audit, legacy_before)
        dump_json(run_dir / "upgrade_legacy_audit.json", audit)
        legacy_first = legacy_before["rows"][0] if legacy_before["rows"] else None
        legacy_ts = legacy_first[3] if legacy_first else None
        probes = _run_probes(
            cursor,
            pair,
            legacy_pair_id=legacy_first[1] if legacy_first else None,
            legacy_timestamp=legacy_ts,
            legacy_timeframe=legacy_first[2] if legacy_first else "1h",
        )
    _assert_probes(probes)
    final_hash = _hash_after_flush(db_path)
    evidence = {
        "mode": "upgrade",
        "db_path": str(db_path),
        "before_hash": before_hash,
        "after_hash": after_hash,
        "final_hash_after_probes": final_hash,
        "hash_equality_expected": False,
        "schema_diff": diff,
        "schema_checks": checks,
        "legacy_audit": audit,
        "probes": probes,
    }
    dump_json(run_dir / "upgrade_evidence.json", evidence)
    print(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description="P3-05A disposable SQLite proof (fresh/upgrade).")
    parser.add_argument("--mode", choices=("fresh", "upgrade"), required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    if not args.run_id or any(sep in args.run_id for sep in ("/", "\\", "..")):
        raise SystemExit("run-id must be a simple path segment")
    run_dir = PROOF_ROOT / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    db_name = "fresh.sqlite3" if args.mode == "fresh" else "upgrade.sqlite3"
    db_path = run_dir / db_name
    if db_path.exists():
        raise SystemExit(f"refusing to overwrite existing disposable DB: {db_path}")
    _setup_environment(db_path)
    if args.mode == "fresh":
        _run_fresh(run_dir, db_path)
    else:
        _run_upgrade(run_dir, db_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
