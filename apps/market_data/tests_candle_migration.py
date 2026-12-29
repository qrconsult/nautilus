"""P3-05B disposable SQLite forward/reverse migration proof (no production DB).

Exact planned paths (chosen before writing):
- New repository proof file: apps/market_data/tests_candle_migration.py
- Disposable proof run directory:
  C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof/<run-id>/
  with fresh.sqlite3, upgrade.sqlite3, fresh_evidence.json,
  upgrade_evidence.json.

Scope (P3-05B only): fresh forward to 0010 then reverse to 0009; upgrade
0009 + synthetic legacy rows -> 0010 -> reverse to 0009; schema restoration;
legacy identity/value/untrusted preservation; controlled new row/observation
reverse limitation; before/after DB hashes as change evidence. Backup/restore
readiness checklist is produced only; actual P3-05C backup/restore drill is
NOT executed. P3-05D PostgreSQL is NOT_RUN. No .env access: dotenv is patched
before Django setup; configured DATABASE_PATH is asserted disposable.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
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

LEGACY_CANDLE_COLUMNS = {
    "id", "pair_id", "timeframe", "timestamp",
    "open", "high", "low", "close", "volume",
}
NEW_CANDLE_COLUMNS = {
    "event_timestamp", "collection_timestamp", "source_exchange",
    "status", "schema_ingestion_version",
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
BACKUP_RESTORE_READINESS_CHECKLIST = [
    "P3-05C only; actual backup/restore drill NOT executed here.",
    "Choose disposable proof DB path and approved disposable backup path under approved temp/proof root; never production/restored/forensic or db.sqlite3.",
    "Create pre-migration backup in P3-05C (P3-05A/05B do not create backup artifacts); record backup path, size, UTC timestamp and SHA256 hash.",
    "Verify backup integrity/hash before restore attempt; preserve backup until operator review.",
    "Restore backup into a separate disposable target path; never overwrite original proof DB or protected resources.",
    "Verify restored DB opens, schema matches pre-migration 0009 state, table/row counts and legacy row identities/keys/values match pre-migration legacy snapshot.",
    "Verify restored legacy rows remain untrusted/diagnostic and new fields absent in 0009 state; no repair/backfill occurs.",
    "Test restore-from-backup as rollback alternative for reverse-migration limitation: new 0010 fields/CandleObservation table are not in old backup; controlled new rows in old backup absent by definition; document data loss of post-backup rows.",
    "Record restore drill log, hashes and PASS/FAIL evidence; hashes are change evidence, never equality acceptance criteria for migration.",
    "No production/restored/forensic DB, .env, PostgreSQL, writer/consumer/runtime, scheduler/collector, PAPER/LIVE or Git-changing operations during P3-05C.",
]
REVERSE_LIMITATION = {
    "controlled_new_rows_remain": True,
    "controlled_new_rows_remain_with_legacy_columns_values": True,
    "controlled_new_rows_become_legacy_shaped_untrusted": True,
    "candle_observation_table_removed": True,
    "candle_observation_rows_lost_with_dropped_table": True,
    "automatic_repair_or_backfill": False,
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
    before_cols = {c["name"]: c for c in before["table_info"].get(CANDLE_TABLE, [])}
    after_cols = {c["name"]: c for c in after["table_info"].get(CANDLE_TABLE, [])}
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
    common_cols = sorted(set(before_cols) & set(after_cols))
    return {
        "added_objects": sorted(after_objects - before_objects),
        "removed_objects": sorted(before_objects - after_objects),
        "candle_columns_added": sorted(set(after_cols) - set(before_cols)),
        "candle_columns_removed": sorted(set(before_cols) - set(after_cols)),
        "legacy_candle_columns_changed": [
            name for name in common_cols
            if before_cols[name] != after_cols[name]
        ],
        "legacy_candle_columns_checked": common_cols,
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


def _has_legacy_unique_and_index(schema: dict) -> bool:
    items = schema["indexes"].get(CANDLE_TABLE, [])
    has_unique = any(
        idx["unique"] and
        [c["name"] for c in idx["columns"]] == ["pair_id", "timeframe", "timestamp"]
        for idx in items
    )
    has_legacy_index = any(
        idx["name"] == "market_data_pair_id_c78b9a_idx" and
        [c["name"] for c in idx["columns"]] == ["pair_id", "timeframe", "timestamp"]
        for idx in items
    )
    return has_unique and has_legacy_index


def _forward_schema_checks(schema: dict) -> dict:
    candle_cols = {c["name"]: c for c in schema["table_info"].get(CANDLE_TABLE, [])}
    obs_cols = {c["name"]: c for c in schema["table_info"].get(OBS_TABLE, [])}
    all_sql = " ".join((o.get("sql") or "") for o in schema["objects"])
    checks = {
        "legacy_candle_columns_present": LEGACY_CANDLE_COLUMNS.issubset(candle_cols),
        "new_candle_columns_present": NEW_CANDLE_COLUMNS.issubset(candle_cols),
        "new_candle_columns_nullable": all(
            candle_cols[name]["notnull"] == 0
            for name in NEW_CANDLE_COLUMNS if name in candle_cols
        ),
        "legacy_candle_columns_not_null_preserved": all(
            candle_cols[name]["notnull"] == 1
            for name in ("pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume")
            if name in candle_cols
        ),
        "observation_table_present": bool(obs_cols),
        "observation_columns_exact": {
            name: (name in obs_cols and obs_cols[name]["notnull"] == notnull)
            for name, notnull in EXPECTED_OBS_COLUMNS.items()
        },
        "observation_no_ohlcv_columns": not any(
            name in obs_cols for name in ("open", "high", "low", "close", "volume")
        ),
        "constraints_present_in_sql": sorted(
            name for name in EXPECTED_CONSTRAINTS if name in all_sql
        ),
        "new_indexes_present": sorted(
            name for name in EXPECTED_NEW_INDEXES
            if any(idx["name"] == name for idx in schema["indexes"].get(CANDLE_TABLE, []) + schema["indexes"].get(OBS_TABLE, []))
        ),
        "legacy_unique_and_index_present": _has_legacy_unique_and_index(schema),
    }
    _assert_forward_checks(checks)
    return checks


def _assert_forward_checks(checks: dict) -> None:
    for key in (
        "legacy_candle_columns_present",
        "new_candle_columns_present",
        "new_candle_columns_nullable",
        "legacy_candle_columns_not_null_preserved",
        "observation_table_present",
        "observation_no_ohlcv_columns",
        "legacy_unique_and_index_present",
    ):
        if checks.get(key) is not True:
            raise AssertionError(f"forward schema check failed: {key}={checks.get(key)!r}")
    obs = checks.get("observation_columns_exact")
    if not isinstance(obs, dict) or set(obs) != set(EXPECTED_OBS_COLUMNS) or not all(v is True for v in obs.values()):
        raise AssertionError(f"forward observation columns check failed: {obs}")
    if set(EXPECTED_NEW_INDEXES) - set(checks.get("new_indexes_present") or []):
        raise AssertionError(f"forward missing indexes: {set(EXPECTED_NEW_INDEXES) - set(checks.get('new_indexes_present') or [])}")
    if set(EXPECTED_CONSTRAINTS) - set(checks.get("constraints_present_in_sql") or []):
        raise AssertionError(f"forward missing constraints: {set(EXPECTED_CONSTRAINTS) - set(checks.get('constraints_present_in_sql') or [])}")


def _reverse_schema_checks(schema: dict, baseline_schema: dict | None = None) -> dict:
    candle_cols = {c["name"]: c for c in schema["table_info"].get(CANDLE_TABLE, [])}
    obs_cols = {c["name"]: c for c in schema["table_info"].get(OBS_TABLE, [])}
    all_sql = " ".join((o.get("sql") or "") for o in schema["objects"])
    all_index_names = {
        idx["name"]
        for items in schema["indexes"].values() for idx in items
    }
    checks = {
        "candle_columns_exact_legacy": set(candle_cols) == LEGACY_CANDLE_COLUMNS,
        "new_candle_columns_absent": not (NEW_CANDLE_COLUMNS & set(candle_cols)),
        "observation_table_absent": not obs_cols and not any(
            o["name"] == OBS_TABLE for o in schema["objects"]
        ),
        "new_indexes_absent": not (EXPECTED_NEW_INDEXES & all_index_names),
        "new_constraints_absent": not any(
            name in all_sql for name in EXPECTED_CONSTRAINTS
        ),
        "legacy_unique_and_index_present": _has_legacy_unique_and_index(schema),
        "legacy_columns_not_null_preserved": all(
            candle_cols[name]["notnull"] == 1
            for name in ("pair_id", "timeframe", "timestamp", "open", "high", "low", "close", "volume")
            if name in candle_cols
        ),
    }
    if baseline_schema is not None:
        baseline_cols = {
            c["name"]: c for c in baseline_schema["table_info"].get(CANDLE_TABLE, [])
        }
        checks["candle_table_info_matches_0009_baseline"] = (
            candle_cols == baseline_cols
        )
        checks["candle_indexes_match_0009_baseline"] = (
            schema["indexes"].get(CANDLE_TABLE, []) ==
            baseline_schema["indexes"].get(CANDLE_TABLE, [])
        )
    _assert_reverse_checks(checks)
    return checks


def _assert_reverse_checks(checks: dict) -> None:
    for key, value in checks.items():
        if value is not True:
            raise AssertionError(f"reverse schema check failed: {key}={value!r}")


def _make_synthetic_pair():
    from apps.exchanges.models import ExchangeAccount, TradingPair

    account = ExchangeAccount.objects.create(
        name="P3-05B Synthetic Disposable",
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
    rows = [list(row) for row in cursor.fetchall()]
    return {"ids": [row[0] for row in rows], "rows": rows, "count": len(rows)}


def _legacy_audit_forward(cursor, before_snapshot):
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume, "
        f"event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version "
        f"FROM {CANDLE_TABLE} WHERE id IN ({','.join('%s' for _ in before_snapshot['ids'])}) "
        f"ORDER BY id",
        tuple(before_snapshot["ids"]),
    )
    after_rows = [list(row) for row in cursor.fetchall()]
    before_by_id = {row[0]: row for row in before_snapshot["rows"]}
    items = []
    for row in after_rows:
        items.append({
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
    audit = {
        "legacy_rows": items,
        "all_legacy_rows_unchanged": all(item["matches_before"] for item in items),
        "all_new_fields_null_on_legacy": all(
            all(v is None for v in item["new_fields"].values()) for item in items
        ),
        "count_after": len(after_rows),
        "before_count": before_snapshot["count"],
        "id_sets_equal": {item["id"] for item in items} == set(before_snapshot["ids"]),
    }
    _assert_legacy_audit(audit, before_snapshot)
    return audit


def _legacy_audit_reverse(cursor, before_snapshot):
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume "
        f"FROM {CANDLE_TABLE} WHERE id IN ({','.join('%s' for _ in before_snapshot['ids'])}) "
        f"ORDER BY id",
        tuple(before_snapshot["ids"]),
    )
    rows = [list(row) for row in cursor.fetchall()]
    before_by_id = {row[0]: row for row in before_snapshot["rows"]}
    items = [
        {
            "id": row[0],
            "matches_before": before_by_id.get(row[0]) == row,
            "legacy_values": row,
        }
        for row in rows
    ]
    audit = {
        "legacy_rows": items,
        "all_legacy_rows_unchanged": all(item["matches_before"] for item in items),
        "count_after": len(rows),
        "before_count": before_snapshot["count"],
        "id_sets_equal": {item["id"] for item in items} == set(before_snapshot["ids"]),
    }
    if audit["all_legacy_rows_unchanged"] is not True:
        raise AssertionError(f"reverse legacy audit failed: {audit}")
    if audit["count_after"] != before_snapshot["count"] or audit["id_sets_equal"] is not True:
        raise AssertionError(f"reverse legacy count/ID audit failed: {audit}")
    return audit


def _assert_legacy_audit(audit: dict, before_snapshot: dict) -> None:
    if audit.get("all_legacy_rows_unchanged") is not True:
        raise AssertionError(f"forward legacy identity/value audit failed: {audit}")
    if audit.get("all_new_fields_null_on_legacy") is not True:
        raise AssertionError(f"forward legacy new-fields-null audit failed: {audit}")
    if audit.get("count_after") != before_snapshot.get("count"):
        raise AssertionError(f"forward legacy count mismatch: {audit}")
    if audit.get("id_sets_equal") is not True:
        raise AssertionError(f"forward legacy ID set mismatch: {audit}")


def _insert_controlled_new_rows(cursor, pair_id: int):
    ts = "2026-01-02 11:00:00"
    cursor.execute(
        f"INSERT INTO {CANDLE_TABLE} "
        "(pair_id, timeframe, timestamp, open, high, low, close, volume, "
        "event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (pair_id, "1h", ts, "150", "160", "140", "155", "750",
         ts, "2026-01-02 11:05:00", "bybit", "OK", "candle-contract-v1"),
    )
    cursor.execute(f"SELECT id FROM {CANDLE_TABLE} WHERE pair_id=%s AND timeframe='1h' AND timestamp=%s", (pair_id, ts))
    controlled_id = cursor.fetchone()[0]
    cursor.execute(
        f"INSERT INTO {OBS_TABLE} "
        "(pair_id, timeframe, event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version, reason_code, detail) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (pair_id, "1h", None, "2026-01-02 12:00:00", None, "MISSING", None, "NO_DATA", None),
    )
    cursor.execute(
        f"INSERT INTO {OBS_TABLE} "
        "(pair_id, timeframe, event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version, reason_code, detail) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (pair_id, "1h", "2026-01-02 12:00:00", "2026-01-02 12:01:00", "bybit", "ERROR", "candle-contract-v1", "READ_TIMEOUT", "synthetic"),
    )
    cursor.execute(f"SELECT COUNT(*) FROM {OBS_TABLE}")
    obs_count = cursor.fetchone()[0]
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume, "
        f"event_timestamp, collection_timestamp, source_exchange, status, schema_ingestion_version "
        f"FROM {CANDLE_TABLE} WHERE id=%s",
        (controlled_id,),
    )
    row = list(cursor.fetchone())
    return {
        "controlled_candle_id": controlled_id,
        "before_reverse_row": row,
        "observation_count_before_reverse": obs_count,
    }


def _controlled_after_reverse(cursor, controlled: dict):
    controlled_id = controlled["controlled_candle_id"]
    cursor.execute(f"PRAGMA table_info({CANDLE_TABLE})")
    candle_cols = {row[1] for row in cursor.fetchall()}
    cursor.execute(
        f"SELECT id, pair_id, timeframe, timestamp, open, high, low, close, volume "
        f"FROM {CANDLE_TABLE} WHERE id=%s",
        (controlled_id,),
    )
    row = cursor.fetchone()
    after_legacy = list(row) if row is not None else None
    before_row = controlled["before_reverse_row"]
    before_legacy = before_row[:9]
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=%s",
        (OBS_TABLE,),
    )
    obs_table_exists = cursor.fetchone() is not None
    result = {
        "controlled_row_still_present": row is not None,
        "controlled_legacy_values_unchanged": after_legacy == before_legacy,
        "controlled_row_legacy_columns_after": after_legacy,
        "new_columns_absent_from_candle": not (NEW_CANDLE_COLUMNS & candle_cols),
        "controlled_row_now_legacy_shaped": (
            row is not None and not (NEW_CANDLE_COLUMNS & candle_cols)
        ),
        "candle_observation_table_absent": not obs_table_exists,
        "observations_lost_with_dropped_table": not obs_table_exists,
    }
    if not all(
        result[key] is True for key in (
            "controlled_row_still_present",
            "controlled_legacy_values_unchanged",
            "new_columns_absent_from_candle",
            "controlled_row_now_legacy_shaped",
            "candle_observation_table_absent",
            "observations_lost_with_dropped_table",
        )
    ):
        raise AssertionError(f"reverse controlled-row/observation limitation check failed: {result}")
    return result


def _setup_environment(db_path: Path):
    absolute = db_path.resolve()
    if PROOF_ROOT.resolve() not in absolute.parents:
        raise RuntimeError(f"disposable DB path outside approved proof root: {absolute}")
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
        raise RuntimeError(f"Django DATABASE_PATH mismatch: {configured} != {absolute}")
    if "db.sqlite3" in str(configured).lower():
        raise RuntimeError(f"refusing non-disposable DB path: {configured}")


def _migrate_to(target: str):
    from django.core.management import call_command

    call_command("migrate", "market_data", target, verbosity=0, interactive=False)


def _run_fresh(run_dir: Path, db_path: Path):
    from django.db import connection

    db_path.touch()
    hash_before = sha256_file(db_path)
    _migrate_to("0010_candle_contract_package_a")
    hash_after_forward = _hash_after_flush(db_path)
    with connection.cursor() as cursor:
        schema_forward = _schema_snapshot(cursor)
        forward_checks = _forward_schema_checks(schema_forward)
        pair = _make_synthetic_pair()[1]
        controlled = _insert_controlled_new_rows(cursor, pair.id)
    hash_before_reverse = _hash_after_flush(db_path)

    _migrate_to("0009_liquidity_hunter")
    hash_after_reverse = _hash_after_flush(db_path)
    with connection.cursor() as cursor:
        schema_reverse = _schema_snapshot(cursor)
        reverse_checks = _reverse_schema_checks(schema_reverse)
        controlled_after = _controlled_after_reverse(cursor, controlled)
    diff_forward_to_reverse = _diff_schemas(schema_forward, schema_reverse)

    evidence = {
        "mode": "fresh",
        "db_path": str(db_path),
        "before_hash": hash_before,
        "after_forward_hash": hash_after_forward,
        "before_reverse_hash": hash_before_reverse,
        "after_reverse_hash": hash_after_reverse,
        "hash_equality_expected": False,
        "forward_checks": forward_checks,
        "reverse_checks": reverse_checks,
        "schema_forward": schema_forward,
        "schema_reverse": schema_reverse,
        "schema_diff_forward_to_reverse": diff_forward_to_reverse,
        "controlled_before_reverse": controlled,
        "controlled_after_reverse": controlled_after,
        "reverse_limitation": REVERSE_LIMITATION,
        "backup_restore_readiness_checklist": BACKUP_RESTORE_READINESS_CHECKLIST,
    }
    dump_json(run_dir / "fresh_evidence.json", evidence)
    print(json.dumps({k: v for k, v in evidence.items() if k not in ("schema_forward", "schema_reverse")}, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def _run_upgrade(run_dir: Path, db_path: Path):
    from django.db import connection

    _migrate_to("0009_liquidity_hunter")
    with connection.cursor() as cursor:
        pair = _make_synthetic_pair()[1]
        _insert_legacy_rows(cursor, pair.id)
        schema_before = _schema_snapshot(cursor)
        legacy_before = _legacy_snapshot(cursor)
    hash_before_forward = _hash_after_flush(db_path)

    _migrate_to("0010_candle_contract_package_a")
    hash_after_forward = _hash_after_flush(db_path)
    with connection.cursor() as cursor:
        schema_forward = _schema_snapshot(cursor)
        forward_checks = _forward_schema_checks(schema_forward)
        legacy_audit_forward = _legacy_audit_forward(cursor, legacy_before)
        controlled = _insert_controlled_new_rows(cursor, pair.id)
    hash_before_reverse = _hash_after_flush(db_path)
    diff_forward = _diff_schemas(schema_before, schema_forward)

    _migrate_to("0009_liquidity_hunter")
    hash_after_reverse = _hash_after_flush(db_path)
    with connection.cursor() as cursor:
        schema_reverse = _schema_snapshot(cursor)
        reverse_checks = _reverse_schema_checks(schema_reverse, baseline_schema=schema_before)
        legacy_audit_reverse = _legacy_audit_reverse(cursor, legacy_before)
        controlled_after = _controlled_after_reverse(cursor, controlled)
    diff_reverse = _diff_schemas(schema_forward, schema_reverse)

    evidence = {
        "mode": "upgrade",
        "db_path": str(db_path),
        "before_forward_hash": hash_before_forward,
        "after_forward_hash": hash_after_forward,
        "before_reverse_hash": hash_before_reverse,
        "after_reverse_hash": hash_after_reverse,
        "hash_equality_expected": False,
        "forward_checks": forward_checks,
        "reverse_checks": reverse_checks,
        "schema_before_0010": schema_before,
        "schema_forward": schema_forward,
        "schema_reverse": schema_reverse,
        "schema_diff_forward": diff_forward,
        "schema_diff_reverse": diff_reverse,
        "legacy_before": legacy_before,
        "legacy_audit_forward": legacy_audit_forward,
        "legacy_audit_reverse": legacy_audit_reverse,
        "controlled_before_reverse": controlled,
        "controlled_after_reverse": controlled_after,
        "reverse_limitation": REVERSE_LIMITATION,
        "backup_restore_readiness_checklist": BACKUP_RESTORE_READINESS_CHECKLIST,
    }
    dump_json(run_dir / "upgrade_evidence.json", evidence)
    print(json.dumps({k: v for k, v in evidence.items() if k not in ("schema_before_0010", "schema_forward", "schema_reverse")}, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def _run_verify(run_dir: Path):
    fresh = json.loads((run_dir / "fresh_evidence.json").read_text(encoding="utf-8"))
    upgrade = json.loads((run_dir / "upgrade_evidence.json").read_text(encoding="utf-8"))
    if fresh["mode"] != "fresh" or upgrade["mode"] != "upgrade":
        raise AssertionError("evidence mode mismatch")
    for label, evidence in (("fresh", fresh), ("upgrade", upgrade)):
        try:
            _assert_forward_checks(evidence["forward_checks"])
            _assert_reverse_checks(evidence["reverse_checks"])
        except AssertionError as exc:
            raise AssertionError(f"{label} stored schema checks failed: {exc}") from exc
        limitation = evidence["reverse_limitation"]
        for key in (
            "controlled_new_rows_remain",
            "controlled_new_rows_remain_with_legacy_columns_values",
            "controlled_new_rows_become_legacy_shaped_untrusted",
            "candle_observation_table_removed",
            "candle_observation_rows_lost_with_dropped_table",
        ):
            if limitation.get(key) is not True:
                raise AssertionError(f"{label} reverse limitation false: {key}={limitation.get(key)!r}")
        if limitation.get("automatic_repair_or_backfill") is not False:
            raise AssertionError(f"{label} automatic_repair_or_backfill must be False")
    # Compare fresh reverse schema to upgrade 0009 baseline for legacy Candle schema.
    fresh_reverse = fresh["schema_reverse"]
    upgrade_before = upgrade["schema_before_0010"]
    fresh_rev_cols = fresh_reverse["table_info"].get(CANDLE_TABLE, [])
    upgrade_cols = upgrade_before["table_info"].get(CANDLE_TABLE, [])
    if fresh_rev_cols != upgrade_cols:
        raise AssertionError("fresh reverse Candle table_info differs from upgrade 0009 baseline")
    if fresh_reverse["indexes"].get(CANDLE_TABLE, []) != upgrade_before["indexes"].get(CANDLE_TABLE, []):
        raise AssertionError("fresh reverse Candle indexes differ from upgrade 0009 baseline")
    if OBS_TABLE in fresh_reverse["table_info"] and fresh_reverse["table_info"][OBS_TABLE]:
        raise AssertionError("fresh reverse still has CandleObservation table")
    result = {
        "verify": "PASS",
        "fresh_reverse_matches_upgrade_0009_legacy_schema": True,
        "fresh_hashes": {
            "before": fresh["before_hash"],
            "after_forward": fresh["after_forward_hash"],
            "before_reverse": fresh["before_reverse_hash"],
            "after_reverse": fresh["after_reverse_hash"],
        },
        "upgrade_hashes": {
            "before_forward": upgrade["before_forward_hash"],
            "after_forward": upgrade["after_forward_hash"],
            "before_reverse": upgrade["before_reverse_hash"],
            "after_reverse": upgrade["after_reverse_hash"],
        },
        "fresh_reverse_limitation": fresh["controlled_after_reverse"],
        "upgrade_legacy_audit_forward": {
            "all_legacy_rows_unchanged": upgrade["legacy_audit_forward"]["all_legacy_rows_unchanged"],
            "all_new_fields_null_on_legacy": upgrade["legacy_audit_forward"]["all_new_fields_null_on_legacy"],
            "count_after": upgrade["legacy_audit_forward"]["count_after"],
        },
        "upgrade_legacy_audit_reverse": {
            "all_legacy_rows_unchanged": upgrade["legacy_audit_reverse"]["all_legacy_rows_unchanged"],
            "count_after": upgrade["legacy_audit_reverse"]["count_after"],
            "before_count": upgrade["legacy_audit_reverse"]["before_count"],
            "id_sets_equal": upgrade["legacy_audit_reverse"]["id_sets_equal"],
        },
        "upgrade_reverse_schema_checks": upgrade["reverse_checks"],
        "upgrade_controlled_after_reverse": upgrade["controlled_after_reverse"],
        "backup_restore_readiness_checklist": upgrade["backup_restore_readiness_checklist"],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description="P3-05B disposable SQLite forward/reverse proof.")
    parser.add_argument("--mode", choices=("fresh", "upgrade", "verify"), required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    if not args.run_id or any(sep in args.run_id for sep in ("/", "\\", "..")):
        raise SystemExit("run-id must be a simple path segment")
    run_dir = PROOF_ROOT / args.run_id
    if args.mode == "verify":
        _run_verify(run_dir)
        return 0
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
